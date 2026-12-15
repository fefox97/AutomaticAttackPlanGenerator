"""Editor-only updates to published Asset Types (PEN-25)."""
import hashlib
import json

from flask import abort, flash, redirect, request, url_for
from flask_security import auth_required, current_user
from flask_wtf import FlaskForm
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from wtforms import IntegerField, HiddenField, StringField, TextAreaField
from wtforms.validators import InputRequired, Length, NumberRange, Optional, Regexp, ValidationError

from apps import db
from apps.catalogs import blueprint
from apps.databases.models import App, AssetTypes, CatalogRevision, Macm, ThreatCatalogue


FIELDS = ('Name', 'Description', 'PrimaryLabel', 'SecondaryLabel', 'Color', 'Ports')
CATALOG = 'AssetTypesCatalog'


def _trim(value):
    return value.strip() if isinstance(value, str) else value


class AssetTypeVersionForm(FlaskForm):
    revision_key = HiddenField(validators=[InputRequired(), Regexp(r'\A[0-9a-f]{64}\Z')])


class AssetTypeEditForm(AssetTypeVersionForm):
    AssetTypeID = IntegerField('Asset Type ID', validators=[InputRequired(), NumberRange(min=1, max=2147483647)])
    Name = StringField('Name', filters=[_trim], validators=[InputRequired(), Length(min=1, max=160)])
    Description = TextAreaField('Description', filters=[_trim], validators=[Optional(), Length(max=4000)])
    PrimaryLabel = StringField('Primary label', filters=[_trim], validators=[
        InputRequired(), Regexp(r'\A[A-Za-z_][A-Za-z0-9_]{0,79}\Z'),
    ])
    SecondaryLabel = StringField('Secondary label', filters=[_trim], validators=[
        Optional(), Regexp(r'\A[A-Za-z_][A-Za-z0-9_]{0,79}\Z'),
    ])
    Color = StringField('Color (#RRGGBB)', filters=[_trim], validators=[
        Optional(), Regexp(r'\A#[0-9A-Fa-f]{6}\Z'),
    ])
    Ports = StringField('Ports (comma-separated)', filters=[_trim], validators=[
        Optional(), Length(max=255), Regexp(r'\A[0-9]{1,5}(?: *, *[0-9]{1,5})*\Z'),
    ])

    def validate_Name(self, field):
        prefix, dot, suffix = (field.data or '').partition('.')
        if not (dot and suffix.strip() and prefix == self.PrimaryLabel.data):
            raise ValidationError('Use PrimaryLabel.Name: the prefix must match the primary label.')

    def validate_Ports(self, field):
        if field.data and any(
            port.strip().isdigit() and not 1 <= int(port.strip()) <= 65535
            for port in field.data.split(',')
        ):
            raise ValidationError('Port numbers must be between 1 and 65535.')


def _asset_record(row):
    return {'AssetTypeID': row.AssetTypeID, **{name: getattr(row, name) for name in FIELDS}}


def _revision_key(row):
    data = json.dumps(_asset_record(row), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()


def _edit_form(row):
    return AssetTypeEditForm(formdata=None, prefix=f'edit-{row.AssetTypeID}-',
                             data={**_asset_record(row), 'revision_key': _revision_key(row)})


def _delete_form(row):
    return AssetTypeVersionForm(formdata=None, prefix=f'delete-{row.AssetTypeID}-',
                                data={'revision_key': _revision_key(row)})


@blueprint.context_processor
def asset_type_action_context():
    allowed = (request.endpoint == 'catalogs_blueprint.asset_types'
               and current_user.is_authenticated and current_user.has_role('editor'))
    return {'can_edit_asset_types': allowed, 'asset_type_edit_form': _edit_form,
            'asset_type_delete_form': _delete_form}


def _reference_blocker(row):
    """Check persisted catalog references and both representations of saved MACMs."""
    from apps.my_modules.utils import MacmUtils
    from neo4j import READ_ACCESS
    from neo4j.exceptions import DriverError, Neo4jError

    name = row.Name.strip().lower()
    if Macm.query.filter(func.lower(func.trim(Macm.Type)) == name).first():
        return 'This asset type is used by a MACM.'
    if ThreatCatalogue.query.filter(
        func.lower(ThreatCatalogue.Asset).contains(name, autoescape=True)
    ).first():
        return 'This asset type is referenced by the Threat Catalogue.'
    database_ids = [app_id for (app_id,) in db.session.query(App.AppID).all()]
    if not database_ids:
        return None
    try:
        with MacmUtils().driver as driver:
            for database_id in database_ids:
                with driver.session(database=database_id, default_access_mode=READ_ACCESS) as session:
                    result = session.run(
                        "MATCH (asset) WHERE toLower(trim(toString(asset.type))) = $type_name "
                        "RETURN 1 AS found LIMIT 1",
                        type_name=name,
                    )
                    if result.single() is not None:
                        return 'This asset type is used by a MACM.'
    except (DriverError, Neo4jError, OSError, TypeError, ValueError):
        return 'The MACM references could not be verified. No changes were saved.'
    return None


def _append_revision(before_rows, after_rows, source, actor):
    from apps.my_modules.utils import Utils

    table = AssetTypes.__tablename__
    before, after = {table: before_rows}, {table: after_rows}
    last = CatalogRevision.query.filter_by(Catalog=CATALOG).order_by(
        CatalogRevision.Version.desc()
    ).with_for_update().first()
    version = last.Version if last else 0
    groups = [(AssetTypes, None, ('AssetTypeID',), 'Name')]

    def record(snapshot, previous, event, editor):
        nonlocal version
        version += 1
        db.session.add(CatalogRevision(
            Catalog=CATALOG, Version=version, Snapshot=snapshot, Actor=editor, Source=event,
            Changes=Utils._catalog_history_changes(previous, snapshot, groups),
        ))

    if last is None:
        record(before, {}, 'baseline', None)
    elif last.Snapshot != before:
        record(before, last.Snapshot or {}, 'outside_reload', None)
    record(after, before, source, actor)


@blueprint.post('/asset-types/<int:asset_id>/<operation>')
@auth_required()
def change_asset_type(asset_id, operation):
    if not current_user.has_role('editor'):
        abort(403)
    if operation not in ('edit', 'delete'):
        abort(404)
    if operation == 'delete' and request.form.get('confirmed') != 'yes':
        abort(400)
    form_class = AssetTypeEditForm if operation == 'edit' else AssetTypeVersionForm
    form = form_class(prefix=f'{operation}-{asset_id}-')
    if not form.validate_on_submit():
        for field in form:
            for error in field.errors:
                flash(f'{field.label.text}: {error}', 'warning')
        return redirect(url_for('.asset_types'))
    try:
        # Match the catalog-first lock order used by the existing Reload.
        rows = AssetTypes.query.order_by(AssetTypes.AssetTypeID).with_for_update().all()
        row = next((candidate for candidate in rows if candidate.AssetTypeID == asset_id), None)
        if row is None:
            abort(404)
        if _revision_key(row) != form.revision_key.data:
            raise ValueError('This entry changed since you opened the page. Review it and try again.')
        before = [_asset_record(candidate) for candidate in rows]
        existing = _asset_record(row)
        if operation == 'delete':
            reason = _reference_blocker(row)
            if reason:
                raise ValueError(reason)
            after = [item for item in before if item['AssetTypeID'] != asset_id]
            db.session.delete(row)
            source = 'editor_delete'
        else:
            update = {'AssetTypeID': form.AssetTypeID.data, **{field: getattr(form, field).data or None for field in FIELDS}}
            if update == existing:
                db.session.rollback()
                flash('Nothing changed.', 'info')
                return redirect(url_for('.asset_types'))
            if any(other.AssetTypeID != asset_id and other.Name.strip().casefold() == update['Name'].casefold()
                   for other in rows):
                raise ValueError('An asset type with this name already exists.')
            if update['AssetTypeID'] != asset_id:
                if any(other.AssetTypeID == update['AssetTypeID'] for other in rows):
                    raise ValueError('An asset type with this ID already exists.')
                suggestions = AssetTypes.metadata.tables.get('AssetTypeSuggestions')
                if suggestions is not None:
                    pending = db.session.execute(select(suggestions.c.payload).where(
                        suggestions.c.status == 'pending'
                    ).with_for_update()).scalars()
                    if any(item.get('AssetTypeID') == update['AssetTypeID'] for item in pending):
                        raise ValueError('This ID is reserved by a pending suggestion.')
            if any(update[field] != existing[field] for field in ('AssetTypeID', 'Name', 'PrimaryLabel', 'SecondaryLabel')):
                reason = _reference_blocker(row)
                if reason:
                    raise ValueError(reason + ' Its ID, name and labels cannot be changed while it is referenced.')
            after = [update if item['AssetTypeID'] == asset_id else item for item in before]
            after.sort(key=lambda item: item['AssetTypeID'])
            for field, value in update.items():
                setattr(row, field, value)
            source = 'editor_edit'
        _append_revision(before, after, source, str(current_user.id))
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'warning')
        return redirect(url_for('.asset_types'))
    except SQLAlchemyError:
        db.session.rollback()
        flash('The update could not be saved. No catalog changes were committed.', 'warning')
        return redirect(url_for('.asset_types'))
    flash('Asset type deleted.' if operation == 'delete' else 'Asset type updated.', 'success')
    return redirect(url_for('.asset_types'))
