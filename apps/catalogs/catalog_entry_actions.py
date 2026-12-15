"""Editorial actions on existing entries in the public catalog pages."""
import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from flask import abort, flash, redirect, request, url_for
from flask_security import auth_required, current_user
from flask_wtf import FlaskForm
from sqlalchemy.exc import SQLAlchemyError
from wtforms import HiddenField
from wtforms.validators import InputRequired, Length, Regexp

from apps import db
from apps.catalogs import blueprint
from apps.databases.models import (
    CatalogRevision, MacmChecks, MethodologyCatalogue,
    Protocols, ThreatCatalogue, ToolCatalogue,
)


@dataclass(frozen=True)
class Catalog:
    model: type
    pk: str
    title: str
    endpoint: str
    fields: tuple
    delete_policy: str = 'locked'

    @property
    def editable_id(self):
        return self.delete_policy != 'locked'

    @property
    def audit_key(self):
        return f'{self.model.__tablename__}Editorial'


CATALOGS = {
    'protocols': Catalog(Protocols, 'ProtocolID', 'Name', 'protocols',
                         ('Name', 'ExtendedName', 'Description', 'ISOLayer'), 'allow'),
    'methodologies': Catalog(MethodologyCatalogue, 'MID', 'Name', 'methodologies',
                             ('Name', 'Description', 'Link'), 'allow'),
    'macm-checks': Catalog(MacmChecks, 'ID', 'Name', 'macm_checks',
                           ('Name', 'Description'), 'inactive'),
    'threat-catalog': Catalog(ThreatCatalogue, 'TID', 'Threat', 'threat_catalog',
                              ('Description', 'Commento')),
    'tools': Catalog(ToolCatalogue, 'ToolID', 'Name', 'tools', ('Name', 'Description')),
}
ENDPOINTS = {f'catalogs_blueprint.{spec.endpoint}': key for key, spec in CATALOGS.items()}
FIELD_LABELS = {'ExtendedName': 'Extended name', 'ISOLayer': 'ISO layer', 'Commento': 'Comment'}
LONG_FIELDS = {'Description', 'Commento'}
REQUIRED_FIELDS = {'protocols': {'Name'}}


class CatalogEntryForm(FlaskForm):
    entry_id = HiddenField(validators=[InputRequired(), Length(max=100)])
    revision = HiddenField(validators=[InputRequired(), Regexp(r'\A[0-9a-f]{64}\Z')])


def is_editor():
    return current_user.is_authenticated and current_user.has_role('editor')


def editorial_values(spec, row):
    return {field: getattr(row, field) for field in spec.fields}


def revision_token(spec, row):
    payload = (getattr(row, spec.pk), editorial_values(spec, row), delete_reason(spec, row))
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def delete_reason(spec, row):
    if spec.delete_policy == 'locked':
        return 'Deletion is unavailable for entries that can be used by operational workflows.'
    if spec.delete_policy == 'inactive' and row.Activated is not False:
        return 'Only inactive MACM checks can be deleted.'
    return None


def row_action_data(spec, row):
    identifier = getattr(row, spec.pk)
    return {
        'id': identifier, 'name': getattr(row, spec.title) or str(identifier),
        'values': editorial_values(spec, row), 'revision': revision_token(spec, row),
        'delete_reason': delete_reason(spec, row),
    }


@blueprint.context_processor
def catalog_entry_action_context():
    key = ENDPOINTS.get(request.endpoint)
    if not key or not is_editor():
        return {'catalog_action_key': None}
    spec = CATALOGS[key]
    return {
        'catalog_can_edit_id': spec.editable_id,
        'catalog_action_key': key, 'catalog_entry_form': CatalogEntryForm(formdata=None),
        'catalog_entry_actions_for': lambda row: row_action_data(spec, row),
        'catalog_action_fields': [
            (field, FIELD_LABELS.get(field, field), field in LONG_FIELDS,
             field in REQUIRED_FIELDS.get(key, ())) for field in spec.fields
        ],
        'catalog_editor_history': CatalogRevision.query.filter_by(Catalog=spec.audit_key)
        .order_by(CatalogRevision.Version.desc()).limit(20).all(),
    }


def validated_edit(key, spec, form_data):
    # Reject unexpected fields, rather than silently accepting operational inputs.
    allowed = set(spec.fields) | {'entry_id', 'revision', 'csrf_token'}
    if spec.editable_id:
        allowed.add('new_entry_id')
    if set(form_data) - allowed:
        raise ValueError('The request contains fields that cannot be edited.')
    updated = {}
    for field in spec.fields:
        submitted = form_data.getlist(field)
        if len(submitted) != 1:
            raise ValueError('Incomplete edit. Reopen the dialog and try again.')
        value = submitted[0].strip()
        limit = 4000 if field in LONG_FIELDS else (1024 if field == 'Link' else 255)
        if len(value) > limit or (not value and field in REQUIRED_FIELDS.get(key, ())):
            raise ValueError(f'Invalid value for {FIELD_LABELS.get(field, field)}.')
        if field == 'Link' and value:
            if any(ch.isspace() or ord(ch) < 32 or ch == '\\' for ch in value):
                raise ValueError('Enter an absolute HTTP or HTTPS link.')
            parsed = urlsplit(value)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None:
                raise ValueError('Enter an absolute HTTP or HTTPS link.')
        updated[field] = value or ('' if field in REQUIRED_FIELDS.get(key, ()) else None)
    return updated


def record_editor_change(spec, row, before, after, operation):
    # Keep editorial audits separate from Reload snapshots; store only edited
    # metadata, never execution details or linked records.
    last = CatalogRevision.query.filter_by(Catalog=spec.audit_key).order_by(
        CatalogRevision.Version.desc()
    ).with_for_update().first()
    entry = {'id': getattr(row, spec.pk), 'name': getattr(row, spec.title)}
    changes = {'added': [], 'updated': [], 'removed': []}
    if operation == 'edit':
        entry['fields'] = [field for field in (spec.pk, *spec.fields) if before[field] != after[field]]
        changes['updated'].append(entry)
    else:
        changes['removed'].append(entry)
    db.session.add(CatalogRevision(
        Catalog=spec.audit_key, Version=1 if last is None else last.Version + 1,
        Actor=str(current_user.id), Source=f'editor_{operation}',
        Snapshot={'before': before, 'after': after}, Changes=changes,
    ))


@blueprint.post('/entries/<catalog>/<operation>')
@auth_required()
def change_catalog_entry(catalog, operation):
    if not is_editor():
        abort(403)
    spec = CATALOGS.get(catalog)
    if spec is None or operation not in ('edit', 'delete'):
        abort(404)
    if operation == 'delete' and spec.delete_policy == 'locked':
        abort(403)
    if operation == 'delete' and request.form.get('confirmed') != 'yes':
        abort(400)
    form = CatalogEntryForm()
    destination = url_for(f'.{spec.endpoint}')
    if not form.validate_on_submit():
        flash('The request expired or is invalid. Reopen the dialog and try again.', 'warning')
        return redirect(destination)
    try:
        # Match the Reload lock order and serialize editor revisions per catalog.
        pk = getattr(spec.model, spec.pk)
        locked_ids = db.session.query(pk).order_by(pk).with_for_update().all()
        identifier = form.entry_id.data if spec.pk == 'TID' else int(form.entry_id.data)
        if not any(row_id == identifier for (row_id,) in locked_ids):
            db.session.rollback()
            abort(404)
        row = spec.model.query.filter(pk == identifier).with_for_update().one()
        if form.revision.data != revision_token(spec, row):
            raise ValueError('This entry changed since you opened the page. Review it and try again.')
        before = {spec.pk: identifier, **editorial_values(spec, row)}
        if operation == 'delete':
            reason = delete_reason(spec, row)
            if reason:
                raise ValueError(reason)
            record_editor_change(spec, row, before, None, operation)
            db.session.delete(row)
        else:
            after = validated_edit(catalog, spec, request.form)
            new_id = identifier
            if spec.editable_id:
                submitted = request.form.getlist('new_entry_id')
                if len(submitted) != 1 or not re.fullmatch(r'[0-9]{1,10}', submitted[0]):
                    raise ValueError('Enter a valid numeric ID.')
                new_id = int(submitted[0])
                if not 1 <= new_id <= 2147483647:
                    raise ValueError('Enter a positive ID up to 2147483647.')
                if new_id != identifier and any(row_id == new_id for (row_id,) in locked_ids):
                    raise ValueError('An entry with this ID already exists.')
            after[spec.pk] = new_id
            if after == before:
                db.session.rollback()
                flash('Nothing changed.', 'info')
                return redirect(destination)
            for field, value in after.items():
                setattr(row, field, value)
            record_editor_change(spec, row, before, after, operation)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'warning')
        return redirect(destination)
    except SQLAlchemyError:
        db.session.rollback()
        flash('This entry could not be saved or is still in use. No changes were committed.', 'warning')
        return redirect(destination)
    flash('Catalog entry deleted.' if operation == 'delete' else 'Catalog entry updated.', 'success')
    return redirect(destination)
