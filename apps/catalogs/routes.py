

from apps.authentication.models import Users
from apps.catalogs import blueprint
from datetime import datetime

from flask import abort, flash, redirect, request, url_for
from flask_wtf import FlaskForm
from sqlalchemy.exc import IntegrityError, OperationalError
from wtforms import StringField, TextAreaField
from wtforms.validators import InputRequired, Length, Optional, Regexp, ValidationError
from flask import current_app as app
from apps.databases.models import AssetTypes, CatalogRevision, Capec, MacmChecks, MethodologyCatalogue, Protocols, ThreatCatalogue, \
    ToolCatalogue

from flask_security import auth_required, current_user

from apps import db, render_template
from apps.databases.models import AssetTypeSuggestion
from apps.catalogs.catalog_suggestions import catalog_suggestions, pending_suggestions, release_id, reserve_id

def _catalog_history(catalog):
    if not current_user.is_authenticated or not (current_user.has_role('editor') or current_user.has_role('admin')):
        return None
    history = CatalogRevision.query.filter_by(Catalog=catalog).order_by(CatalogRevision.Version.desc()).limit(20).all()
    return history


@blueprint.route('/capec', methods=['GET'])
def capec():
    try:
        table = Capec.query.order_by(Capec.abstraction_order, Capec.Capec_ID).all()
        meta_attack_pattern_number = Capec.query.filter(Capec.Abstraction=='Meta').count()
        standard_attack_pattern_number = Capec.query.filter(Capec.Abstraction=='Standard').count()
        detailed_attack_pattern_number = Capec.query.filter(Capec.Abstraction=='Detailed').count()
        if len(table) == 0:
            table = None
            meta_attack_pattern_number = None
            standard_attack_pattern_number = None
            detailed_attack_pattern_number = None
    except:
        app.logger.error('Exception occurred while trying to serve ' + request.path, exc_info=True)
        table = None
        meta_attack_pattern_number = None
        standard_attack_pattern_number = None
        detailed_attack_pattern_number = None
    return render_template(f"catalogs/capec.html", segment=get_segment(request), table=table, meta_attack_pattern_number=meta_attack_pattern_number, standard_attack_pattern_number=standard_attack_pattern_number, detailed_attack_pattern_number=detailed_attack_pattern_number, catalog_history=_catalog_history('Capec'))

@blueprint.route('/capec-detail', methods=['GET'])
def capec_detail():
    selected_id = request.args.get('id')
    selected_attack_pattern = Capec.query.filter_by(Capec_ID=selected_id).first()
    return render_template(f"catalogs/capec-detail.html", segment=get_segment(request), data=selected_attack_pattern)

@blueprint.route('/threat-catalog', methods=['GET'])
def threat_catalog():
    try:
        table = ThreatCatalogue.query.all()
        if len(table) == 0:
            table = None
    except:
        table = None
    return render_template(f"catalogs/threat-catalog.html", segment=get_segment(request), table=table, catalog_history=_catalog_history('ThreatCatalog'))

@blueprint.route('/tools', methods=['GET'])
def tools():
    try:
        table = ToolCatalogue.query.all()
        if len(table) == 0:
            table = None
    except:
        table = None
    return render_template(f"catalogs/tools.html", segment=get_segment(request), table=table, catalog_history=_catalog_history('ToolCatalog'))

def _strip_text(value):
    return value.strip() if isinstance(value, str) else value


def _asset_type_name_matches_primary_label(name, primary_label):
    prefix, dot, suffix = (name or '').partition('.')
    return bool(primary_label and dot and suffix.strip() and prefix == primary_label)


class AssetTypeSuggestionForm(FlaskForm):
    Name = StringField('Name', filters=[_strip_text], validators=[InputRequired(), Length(min=1, max=160)])
    Description = TextAreaField('Description', filters=[_strip_text], validators=[Optional(), Length(max=4000)])
    PrimaryLabel = StringField('Primary label', filters=[_strip_text], validators=[
        InputRequired(), Regexp(r'\A[A-Za-z_][A-Za-z0-9_]{0,79}\Z', message='Enter one identifier using letters, digits or underscores.'),
    ])
    SecondaryLabel = StringField('Secondary label', filters=[_strip_text], validators=[
        Optional(), Regexp(r'\A[A-Za-z_][A-Za-z0-9_]{0,79}\Z', message='Enter one identifier using letters, digits or underscores.'),
    ])
    Color = StringField('Color (#RRGGBB)', filters=[_strip_text], validators=[
        Optional(), Regexp(r'\A#[0-9A-Fa-f]{6}\Z', message='Enter a six-digit hex color, for example #336699.'),
    ])
    Ports = StringField('Ports (comma-separated)', filters=[_strip_text], validators=[
        Optional(), Length(max=255), Regexp(r'\A[0-9]{1,5}(?: *, *[0-9]{1,5})*\Z', message='Enter comma-separated port numbers.'),
    ])

    def validate_Name(self, field):
        if not _asset_type_name_matches_primary_label(field.data, self.PrimaryLabel.data):
            raise ValidationError('Use PrimaryLabel.Name: the part before the first dot must match the primary label.')

    def validate_Ports(self, field):
        if field.data and any(port.strip().isdigit() and not 1 <= int(port.strip()) <= 65535 for port in field.data.split(',')):
            raise ValidationError('Port numbers must be between 1 and 65535.')


def _asset_type_suggestion_payload(form, next_id):
    return {'AssetTypeID': next_id, **{
        field: getattr(form, field).data or None
        for field in ('Name', 'Description', 'PrimaryLabel', 'SecondaryLabel', 'Color', 'Ports')
    }}


def _next_asset_type_id(assets, pending):
    latest = max(
        max((asset.AssetTypeID for asset in assets), default=0),
        max((suggestion.payload['AssetTypeID'] for suggestion in pending), default=0),
    )
    return latest + 1 if latest < 2**31 - 1 else None


def _lock_asset_types():
    return AssetTypes.query.order_by(AssetTypes.AssetTypeID).with_for_update().all()


def _pending_asset_type_suggestions():
    return pending_suggestions('asset-types')


def _asset_type_exists(payload, assets):
    name = payload['Name'].strip().casefold()
    return any(asset.AssetTypeID == payload['AssetTypeID'] or asset.Name.strip().casefold() == name
               for asset in assets)


@blueprint.post('/asset-types/suggestions')
@auth_required()
def suggest_asset_type():
    if not current_user.has_role('catalog-contributor'):
        abort(403)
    form = AssetTypeSuggestionForm()
    if not form.validate_on_submit():
        return _render_asset_types(form), 400
    try:
        # Serialize allocation with other suggestions, approvals, and catalog Reload.
        assets = _lock_asset_types()
        pending = _pending_asset_type_suggestions().with_for_update().all()
        next_id = _next_asset_type_id(assets, pending)
        if next_id is None:
            db.session.rollback()
            return _render_asset_types(form), 409
        payload = _asset_type_suggestion_payload(form, next_id)
        if _asset_type_exists(payload, assets):
            db.session.rollback()
            form.Name.errors.append('An asset type with this name already exists.')
            return _render_asset_types(form), 409
        reserve_id('asset-types', next_id)
        db.session.add(AssetTypeSuggestion(payload={**payload, '_catalog': 'asset-types'}, proposed_by=current_user.id))
        db.session.commit()
    except (IntegrityError, OperationalError):
        db.session.rollback()
        flash('The catalog changed during submission. Open the form and try again.', 'warning')
        return redirect(url_for('.asset_types'))
    flash('Suggestion submitted for review.', 'success')
    return redirect(url_for('.asset_types'))


def _approve_asset_type(payload, assets):
    from apps.my_modules.utils import Utils

    if not _asset_type_name_matches_primary_label(payload['Name'], payload.get('PrimaryLabel')):
        raise ValueError('The asset type name must start with its primary label followed by a dot.')
    if _asset_type_exists(payload, assets):
        raise ValueError('An asset type with this ID or name already exists.')
    catalog = 'AssetTypesCatalog'
    last = CatalogRevision.query.filter_by(Catalog=catalog).order_by(
        CatalogRevision.Version.desc()
    ).with_for_update().first()
    version = last.Version if last else 0
    table = AssetTypes.__tablename__
    columns = [column.name for column in AssetTypes.__table__.columns]
    before = {table: [{column: getattr(asset, column) for column in columns} for asset in assets]}
    groups = [(AssetTypes, None, ('AssetTypeID',), 'Name')]

    def record(snapshot, previous, source, actor):
        nonlocal version
        version += 1
        db.session.add(CatalogRevision(
            Catalog=catalog, Version=version, Snapshot=snapshot, Actor=actor, Source=source,
            Changes=Utils._catalog_history_changes(previous, snapshot, groups),
        ))

    if last is None:
        record(before, {}, 'baseline', None)
    elif last.Snapshot != before:
        record(before, last.Snapshot or {}, 'outside_reload', None)
    after = {table: sorted(before[table] + [payload], key=lambda row: row['AssetTypeID'])}
    db.session.add(AssetTypes(**payload))
    record(after, before, 'suggestion_approved', str(current_user.id))


@blueprint.post('/asset-types/suggestions/<int:suggestion_id>/<decision>')
@auth_required()
def review_asset_type_suggestion(suggestion_id, decision):
    if not current_user.has_role('editor'):
        abort(403)
    if decision not in ('approve', 'reject'):
        abort(404)
    if decision == 'reject' and not FlaskForm().validate_on_submit():
        abort(400)
    try:
        # Approval follows the catalog-first lock order used by submission and Reload.
        assets = _lock_asset_types() if decision == 'approve' else None
        suggestion = catalog_suggestions('asset-types').filter_by(id=suggestion_id).with_for_update().first()
        if suggestion is None:
            abort(404)
        if suggestion.status != 'pending':
            db.session.rollback()
            flash('This suggestion has already been reviewed.', 'warning')
            return redirect(url_for('.asset_types'))
        if decision == 'approve':
            edit_form = AssetTypeSuggestionForm(prefix=f'review-{suggestion.id}-')
            if not edit_form.validate_on_submit():
                db.session.rollback()
                return _render_asset_types(approval_form=edit_form, approval_id=suggestion_id), 400
            payload = _asset_type_suggestion_payload(edit_form, suggestion.payload['AssetTypeID'])
            try:
                _approve_asset_type(payload, assets)
            except ValueError as exc:
                db.session.rollback()
                edit_form.Name.errors.append(str(exc))
                return _render_asset_types(approval_form=edit_form, approval_id=suggestion_id), 409
        suggestion.status = 'approved' if decision == 'approve' else 'rejected'
        suggestion.reviewed_by = current_user.id
        suggestion.reviewed_at = datetime.utcnow()
        release_id('asset-types', suggestion.payload['AssetTypeID'])
        db.session.commit()
    except (IntegrityError, OperationalError):
        db.session.rollback()
        flash('The catalog changed during review. Reload the page and try again.', 'warning')
        return redirect(url_for('.asset_types'))
    flash('Suggestion approved.' if decision == 'approve' else 'Suggestion rejected.', 'success')
    return redirect(url_for('.asset_types'))


@blueprint.route('/asset-types', methods=['GET'])
def asset_types():
    return _render_asset_types()


def _render_asset_types(form=None, approval_form=None, approval_id=None):
    try:
        table = AssetTypes.query.all()
        if len(table) == 0:
            table = None
    except:
        table = None

    can_suggest = current_user.is_authenticated and current_user.has_role('catalog-contributor')
    can_review = current_user.is_authenticated and current_user.has_role('editor')
    pending = _pending_asset_type_suggestions().all() if can_review or can_suggest else ()
    next_proposal_id = _next_asset_type_id(table or (), pending) if can_suggest else None
    author_ids = {suggestion.proposed_by for suggestion in pending} if can_review else set()
    proposal_authors = dict(db.session.query(Users.id, Users.username).filter(
        Users.id.in_(author_ids)
    ).all()) if author_ids else {}
    approval_forms = {
        suggestion.id: approval_form if suggestion.id == approval_id else
        AssetTypeSuggestionForm(prefix=f'review-{suggestion.id}-', data=suggestion.payload)
        for suggestion in pending
    } if can_review else {}
    return render_template("catalogs/asset-types.html", segment=get_segment(request), table=table,
                           catalog_history=_catalog_history('AssetTypesCatalog'),
                           suggestion_form=(form if form is not None else AssetTypeSuggestionForm()) if can_suggest else None,
                           next_proposal_id=next_proposal_id,
                           reopen_suggestion=form is not None,
                           pending_suggestions=pending if can_review else (), proposal_authors=proposal_authors,
                           approval_forms=approval_forms, reopen_approval_id=approval_id,
                           review_form=FlaskForm() if can_review else None)

@blueprint.route('/protocols', methods=['GET'])
def protocols():
    try:
        table = Protocols.query.all()
        if len(table) == 0:
            table = None
    except:
        table = None
    return render_template(f"catalogs/protocols.html", segment=get_segment(request), table=table, catalog_history=_catalog_history('ProtocolsCatalog'))

@blueprint.route('/methodologies', methods=['GET'])
def methodologies():
    try:
        table = MethodologyCatalogue.query.all()
        if len(table) == 0:
            table = None
    except:
        table = None
    return render_template(f"catalogs/methodologies.html", segment=get_segment(request), table=table, catalog_history=_catalog_history('MethodologyCatalog'))

@blueprint.route('/macm-checks', methods=['GET'])
def macm_checks():
    try:
        table = MacmChecks.query.all()
        if len(table) == 0:
            table = None
    except:
        table = None
    return render_template(f"catalogs/macm-checks.html", segment=get_segment(request), table=table, catalog_history=_catalog_history('MACMChecksCatalog'))

# Helper - Extract current page name from request
def get_segment(request):
    try:
        segment = request.path.split('/')
        if segment == '':
            segment = 'index'
        return segment
    except:
        return None



