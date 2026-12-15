"""Shared proposal queue and per-catalog reservations (PEN-23)."""
from dataclasses import dataclass
from datetime import datetime
import json
import re
from urllib.parse import urlsplit

from flask import abort, flash, redirect, request, url_for
from flask_security import auth_required, current_user
from flask_wtf import FlaskForm
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from wtforms import SelectField, SelectMultipleField, StringField, TextAreaField
from wtforms.validators import DataRequired, Length, Optional

from apps import db
from apps.authentication.models import Users
from apps.catalogs import blueprint
from apps.databases.models import (AssetTypes, AssetTypeSuggestion, Capec, CapecThreatRel,
    CapecToolRel, CatalogRevision, CatalogSuggestionReservation, MacmChecks,
    MethodologyCatalogue, PentestPhases, Protocols, ThreatCatalogue, ToolCatalogue, ToolPhaseRel)


@dataclass(frozen=True)
class Catalog:
    model: type
    pk: str
    history: str
    singular: str
    fields: tuple
    title: str = 'Name'
    endpoint: str = ''


CATALOGS = {
    'protocols': Catalog(Protocols, 'ProtocolID', 'ProtocolsCatalog', 'protocol',
        ('Name', 'ExtendedName', 'Description', 'ISOLayer', 'Relationship', 'Ports')),
    'methodologies': Catalog(MethodologyCatalogue, 'MID', 'MethodologyCatalog', 'methodology',
        ('Name', 'AssetType', 'Description', 'Link')),
    'threat-catalog': Catalog(ThreatCatalogue, 'TID', 'ThreatCatalog', 'threat',
        ('Asset', 'Threat', 'Description', 'STRIDE', 'Compromised', 'PreC', 'PreI', 'PreA',
         'PreCondition', 'PostC', 'PostI', 'PostA', 'PostCondition', 'Commento',
         'EasyOfDiscovery', 'EasyOfExploit', 'Awareness', 'IntrusionDetection',
         'LossOfConfidentiality', 'LossOfIntegrity', 'LossOfAvailability', 'LossOfAccountability',
         'CapecIDs'), 'Threat', 'threat_catalog'),
    'tools': Catalog(ToolCatalogue, 'ToolID', 'ToolCatalog', 'tool',
        ('Name', 'Description', 'CapecID', 'PhaseID', 'CypherQuery', 'Command',
         'IsExecutable', 'ReportParser', 'AllowedReportExtensions')),
    'macm-checks': Catalog(MacmChecks, 'ID', 'MACMChecksCatalog', 'MACM check',
        ('Name', 'Description', 'Query', 'Activated'), endpoint='macm_checks'),
}
ENTRY_KEYS = {'asset-types': 'AssetTypeID', **{key: spec.pk for key, spec in CATALOGS.items()}}
LABELS = {'ExtendedName': 'Extended name', 'AssetType': 'Asset type', 'ISOLayer': 'ISO layer'}
JSON_FIELDS = {'CapecIDs', 'CapecID', 'PhaseID', 'AllowedReportExtensions', 'PreC', 'PreI', 'PreA',
               'PreCondition', 'PostC', 'PostI', 'PostA', 'PostCondition'}
INTEGER_FIELDS = {'EasyOfDiscovery', 'EasyOfExploit', 'Awareness', 'IntrusionDetection',
                  'LossOfConfidentiality', 'LossOfIntegrity', 'LossOfAvailability', 'LossOfAccountability'}
BOOLEAN_FIELDS = {'IsExecutable', 'Activated'}
MULTILINE_FIELDS = {'Description', 'Query', 'CypherQuery', 'Command', 'Commento', 'ReportParser'} | JSON_FIELDS
REFERENCE_LIST_FIELDS = {'CapecIDs', 'CapecID', 'PhaseID'}


def catalog_suggestions(catalog):
    if catalog not in ENTRY_KEYS:
        raise ValueError('Unknown suggestion catalog.')
    scope = AssetTypeSuggestion.payload['_catalog'].as_string()
    # Existing Asset Types proposals predate the catalog discriminator.
    condition = or_(scope == catalog, scope.is_(None)) if catalog == 'asset-types' else scope == catalog
    return AssetTypeSuggestion.query.filter(condition)


def pending_suggestions(catalog):
    return catalog_suggestions(catalog).filter_by(status='pending').order_by(
        AssetTypeSuggestion.proposed_at, AssetTypeSuggestion.id)


def is_catalog_id_reserved(catalog, entry_id):
    """Call inside the catalog write transaction, after locking its rows."""
    reserved = db.session.get(CatalogSuggestionReservation, (catalog, entry_id), with_for_update=True)
    if reserved is not None:
        return True
    # Covers pre-existing Asset Types proposals without reservation rows.
    return any(s.payload.get(ENTRY_KEYS[catalog]) == entry_id
               for s in pending_suggestions(catalog).with_for_update().all())


def reserve_id(catalog, entry_id):
    db.session.add(CatalogSuggestionReservation(catalog=catalog, entry_id=entry_id))


def release_id(catalog, entry_id):
    row = db.session.get(CatalogSuggestionReservation, (catalog, entry_id), with_for_update=True)
    if row is not None:
        db.session.delete(row)


def _trim(value):
    return value.strip() if isinstance(value, str) else value


def catalog_form_type(spec):
    fields = {}
    for key in spec.fields:
        if key in REFERENCE_LIST_FIELDS:
            fields[key] = SelectMultipleField(LABELS.get(key, key), choices=[], validate_choice=False)
            continue
        if (spec.model is ThreatCatalogue and key == 'Asset') or (spec.model is MethodologyCatalogue and key == 'AssetType'):
            fields[key] = SelectField(LABELS.get(key, key), choices=[], validate_choice=False,
                                      validators=[DataRequired()] if spec.model is ThreatCatalogue else [Optional()])
            continue
        if key in BOOLEAN_FIELDS:
            fields[key] = SelectField(LABELS.get(key, key), choices=[('false', 'No'), ('true', 'Yes')], default='false')
            continue
        limit = 65535 if key in MULTILINE_FIELDS else 1024 if key == 'Link' else 255
        field_type = TextAreaField if key in MULTILINE_FIELDS else StringField
        fields[key] = field_type(LABELS.get(key, key), filters=[_trim], validators=[
            DataRequired() if key == spec.title else Optional(), Length(max=limit),
        ])
    return type('CatalogProposalForm', (FlaskForm,), fields)


FORMS = {key: catalog_form_type(spec) for key, spec in CATALOGS.items()}


def _valid_payload(form, spec, entry_id):
    expected = {field.name for field in form}
    optional_multiple = {getattr(form, name).name for name in REFERENCE_LIST_FIELDS if name in spec.fields}
    if not form.validate_on_submit() or set(request.form) - expected or expected - set(request.form) - optional_multiple:
        raise ValueError('Check the highlighted fields and try again.')
    if any(len(request.form.getlist(field.name)) != 1 for field in form if field.name not in optional_multiple):
        raise ValueError('The proposal contains repeated fields.')
    payload = {field: getattr(form, field).data or None for field in spec.fields}
    for field in spec.fields:
        raw = payload[field]
        if field in BOOLEAN_FIELDS:
            payload[field] = raw == 'true'
        elif field in JSON_FIELDS and field not in REFERENCE_LIST_FIELDS and raw:
            try:
                payload[field] = json.loads(raw)
            except ValueError:
                getattr(form, field).errors.append('Enter valid JSON.')
                raise ValueError('Check the highlighted fields and try again.')
        elif field in INTEGER_FIELDS:
            if raw is None:
                payload[field] = 5
            elif re.fullmatch(r'-?[0-9]+', raw) and -(2 ** 31) <= int(raw) < 2 ** 31:
                payload[field] = int(raw)
            else:
                getattr(form, field).errors.append('Enter a valid integer.')
                raise ValueError('Check the highlighted fields and try again.')
    if payload.get('Link'):
        link = payload['Link']
        try:
            parsed = urlsplit(link)
            valid = (parsed.scheme in ('http', 'https') and parsed.hostname and parsed.username is None
                     and not any(c.isspace() or c == chr(92) or ord(c) < 32 for c in link))
        except ValueError:
            valid = False
        if not valid:
            form.Link.errors.append('Enter an absolute HTTP or HTTPS link.')
            raise ValueError('Check the highlighted fields and try again.')
    for field, model, column in (('CapecIDs', Capec, Capec.Capec_ID),
                                  ('CapecID', Capec, Capec.Capec_ID),
                                  ('PhaseID', PentestPhases, PentestPhases.PhaseID)):
        if field not in payload or payload[field] is None:
            continue
        values = payload[field]
        if not isinstance(values, list) or any(isinstance(v, bool) or not str(v).isascii() or not str(v).isdigit() for v in values):
            getattr(form, field).errors.append('Enter a JSON array of numeric IDs.')
            raise ValueError('Check the highlighted fields and try again.')
        ids = [int(value) for value in values]
        found = {value for (value,) in db.session.query(column).filter(column.in_(ids)).with_for_update().all()}
        if len(set(ids)) != len(ids) or set(ids) != found:
            getattr(form, field).errors.append('IDs must be unique and exist in the catalog.')
            raise ValueError('Check the highlighted fields and try again.')
    extensions = payload.get('AllowedReportExtensions')
    if extensions is not None and (not isinstance(extensions, list) or any(not isinstance(v, str) for v in extensions)):
        form.AllowedReportExtensions.errors.append('Enter a JSON array of strings.')
        raise ValueError('Check the highlighted fields and try again.')
    asset_field = 'AssetType' if spec.model is MethodologyCatalogue else 'Asset' if spec.model is ThreatCatalogue else None
    if asset_field and payload[asset_field]:
        if not AssetTypes.query.filter_by(Name=payload[asset_field]).with_for_update().first():
            getattr(form, asset_field).errors.append('Select an existing asset type.')
            raise ValueError('Check the highlighted fields and try again.')
    return {spec.pk: entry_id, **payload}


def _catalog_rows(spec, lock=False):
    query = spec.model.query.order_by(getattr(spec.model, spec.pk))
    return (query.with_for_update() if lock else query).all()


def _next_id(spec, rows, pending):
    values = [getattr(row, spec.pk) for row in rows] + [s.payload[spec.pk] for s in pending]
    if spec.model is ThreatCatalogue:
        values = [int(match.group(1)) for value in values if (match := re.fullmatch(r'T([0-9]+)', str(value), re.IGNORECASE))]
    latest = max([0] + values)
    if latest >= 2147483647:
        raise ValueError('No more IDs are available.')
    return latest + 1


def _check_name(spec, payload, rows):
    # Threat descriptions can recur across assets (and even within an asset).
    if spec.model is ThreatCatalogue:
        return
    if any((getattr(row, spec.title) or '').strip().casefold() == payload[spec.title].casefold() for row in rows):
        raise ValueError('An entry with this name already exists.')


def _publish(spec, rows, payload):
    from apps.my_modules.utils import Utils
    groups = [(spec.model, None, (spec.pk,), spec.title)]
    if spec.model is ThreatCatalogue:
        groups.append((CapecThreatRel, None, ('Capec_ID', 'TID'), None))
    elif spec.model is ToolCatalogue:
        groups.extend([(PentestPhases, None, ('PhaseID',), 'PhaseName'),
                       (CapecToolRel, None, ('ToolID', 'Capec_ID'), None),
                       (ToolPhaseRel, None, ('ToolID', 'PhaseID'), None)])

    def snapshot():
        state = {}
        for model, _, keys, _ in groups:
            columns = [c for c in model.__table__.columns if c.name in keys or not c.primary_key]
            query = db.session.query(*(getattr(model, c.name) for c in columns)).order_by(
                *(getattr(model, key) for key in keys)).with_for_update()
            state[model.__tablename__] = [Utils._catalog_history_json_value(
                dict(zip((column.name for column in columns), item))) for item in query]
        return state

    before = snapshot()
    last = CatalogRevision.query.filter_by(Catalog=spec.history).order_by(
        CatalogRevision.Version.desc()).with_for_update().first()
    version = last.Version if last else 0
    def record(state, previous, source, actor):
        nonlocal version
        version += 1
        db.session.add(CatalogRevision(Catalog=spec.history, Version=version, Snapshot=state,
            Source=source, Actor=actor, Changes=Utils._catalog_history_changes(previous, state, groups)))
    if last is None:
        record(before, {}, 'baseline', None)
    elif last.Snapshot != before:
        record(before, last.Snapshot or {}, 'outside_reload', None)
    values = dict(payload)
    capec_ids = values.pop('CapecIDs', []) or []
    # Model constructors treat lists as scalars; assign JSON fields directly.
    entry = spec.model()
    for key, value in values.items():
        setattr(entry, key, value)
    db.session.add(entry)
    db.session.flush()
    if spec.model is ThreatCatalogue:
        for capec_id in capec_ids:
            db.session.add(CapecThreatRel(Capec_ID=int(capec_id), TID=values['TID']))
    elif spec.model is ToolCatalogue:
        for capec_id in values.get('CapecID') or []:
            db.session.add(CapecToolRel(Capec_ID=int(capec_id), ToolID=values['ToolID']))
        for phase_id in values.get('PhaseID') or []:
            db.session.add(ToolPhaseRel(ToolID=values['ToolID'], PhaseID=int(phase_id)))
    db.session.flush()
    record(snapshot(), before, 'suggestion_approved', str(current_user.id))


def _spec(catalog):
    if catalog not in CATALOGS:
        abort(404)
    return CATALOGS[catalog]


@blueprint.post('/<catalog>/entry-suggestions')
@auth_required()
def submit_catalog_suggestion(catalog):
    spec = _spec(catalog)
    if not current_user.has_role('catalog-contributor'):
        abort(403)
    target = url_for(f'.{spec.endpoint or catalog}')
    form = FORMS[catalog]()
    try:
        rows = _catalog_rows(spec, lock=True)
        pending = pending_suggestions(catalog).with_for_update().all()
        entry_id = _next_id(spec, rows, pending)
        payload = _valid_payload(form, spec, f'T{entry_id}' if spec.model is ThreatCatalogue else entry_id)
        _check_name(spec, payload, rows)
        reserve_id(catalog, entry_id)
        db.session.add(AssetTypeSuggestion(payload={**payload, '_catalog': catalog},
                                           proposed_by=current_user.id))
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return _render_proposal_error(catalog, str(exc), form=form), 400
    except SQLAlchemyError:
        db.session.rollback()
        return _render_proposal_error(catalog, 'No proposal was saved. Try again.', form=form), 409
    flash('Suggestion submitted for review.', 'catalog-suggestion-success')
    return redirect(target)


@blueprint.post('/<catalog>/entry-suggestions/<int:suggestion_id>/<decision>')
@auth_required()
def review_catalog_suggestion(catalog, suggestion_id, decision):
    spec = _spec(catalog)
    if not current_user.has_role('editor'):
        abort(403)
    if decision not in ('approve', 'reject'):
        abort(404)
    target = url_for(f'.{spec.endpoint or catalog}')
    form = FORMS[catalog](prefix=f'review-{suggestion_id}-') if decision == 'approve' else None
    try:
        rows = _catalog_rows(spec, lock=True)
        suggestion = catalog_suggestions(catalog).filter_by(id=suggestion_id).with_for_update().first()
        if suggestion is None:
            abort(404)
        if suggestion.status != 'pending':
            raise ValueError('This suggestion has already been reviewed.')
        entry_id = suggestion.payload[spec.pk]
        if decision == 'approve':
            payload = _valid_payload(form, spec, entry_id)
            if any(getattr(row, spec.pk) == entry_id for row in rows):
                raise ValueError('This ID is already in use. No entry was published.')
            _check_name(spec, payload, rows)
            _publish(spec, rows, payload)
        elif not FlaskForm().validate_on_submit():
            abort(400)
        suggestion.status = 'approved' if decision == 'approve' else 'rejected'
        suggestion.reviewed_at = datetime.utcnow()
        suggestion.reviewed_by = current_user.id
        release_id(catalog, int(entry_id[1:]) if spec.model is ThreatCatalogue else entry_id)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        if form is not None:
            return _render_proposal_error(catalog, str(exc), approval_form=form, approval_id=suggestion_id), 400
        flash(str(exc), 'catalog-suggestion-warning')
        return redirect(target)
    except SQLAlchemyError:
        db.session.rollback()
        if form is not None:
            return _render_proposal_error(catalog, 'No changes were saved. Try again.', approval_form=form, approval_id=suggestion_id), 409
        flash('No changes were saved. Reload the page and try again.', 'catalog-suggestion-warning')
        return redirect(target)
    flash('Suggestion approved.' if decision == 'approve' else 'Suggestion rejected.',
          'catalog-suggestion-success')
    return redirect(target)


def _form_data(payload):
    return {key: ([str(item) for item in value] if key in REFERENCE_LIST_FIELDS and isinstance(value, list)
                  else json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict, bool)) else value)
            for key, value in payload.items()}


def _proposal_context(catalog, form=None, approval_form=None, approval_id=None):
    if catalog not in CATALOGS or not current_user.is_authenticated:
        return {}
    can_suggest = current_user.has_role('catalog-contributor')
    can_review = current_user.has_role('editor')
    if not (can_suggest or can_review):
        return {}
    spec = CATALOGS[catalog]
    pending = pending_suggestions(catalog).all()
    ids = {s.proposed_by for s in pending} if can_review else set()
    authors = dict(db.session.query(Users.id, Users.username).filter(Users.id.in_(ids)).all()) if ids else {}
    try:
        next_id = _next_id(spec, _catalog_rows(spec), pending) if can_suggest else None
    except ValueError:
        next_id = None
    if next_id is not None and spec.model is ThreatCatalogue:
        next_id = f'T{next_id}'
    proposal_form = (form if form is not None else FORMS[catalog](formdata=None)) if can_suggest else None
    approval_forms = {s.id: approval_form if s.id == approval_id else
                      FORMS[catalog](formdata=None, prefix=f'review-{s.id}-', data=_form_data(s.payload))
                      for s in pending} if can_review else {}
    forms = ([proposal_form] if proposal_form is not None else []) + list(approval_forms.values())
    if forms:
        asset_names = [name for (name,) in db.session.query(AssetTypes.Name).order_by(AssetTypes.Name).all()] if catalog in ('methodologies', 'threat-catalog') else []
        capecs = db.session.query(Capec.Capec_ID, Capec.Name).order_by(Capec.Capec_ID).all() if catalog in ('tools', 'threat-catalog') else []
        phases = db.session.query(PentestPhases.PhaseID, PentestPhases.PhaseName).order_by(PentestPhases.PhaseID).all() if catalog == 'tools' else []
        for item in forms:
            for name in ('Asset', 'AssetType'):
                if hasattr(item, name):
                    field = getattr(item, name)
                    field.choices = [('', 'Select an asset type')] + [(value, value) for value in asset_names]
                    if field.data and field.data not in asset_names:
                        field.choices.append((field.data, f'{field.data} (unavailable)'))
            for name in ('CapecIDs', 'CapecID', 'PhaseID'):
                if hasattr(item, name):
                    choices = phases if name == 'PhaseID' else capecs
                    field = getattr(item, name)
                    field.choices = [(str(identifier), f'{identifier} — {label or ""}') for identifier, label in choices]
                    known = {value for value, _ in field.choices}
                    field.choices.extend((value, f'{value} (unavailable)') for value in (field.data or []) if value not in known)
    return {'proposal_catalog': catalog, 'proposal_spec': spec, 'proposal_next_id': next_id,
            'proposal_form': proposal_form,
            'proposal_pending': pending if can_review else (), 'proposal_review': can_review,
            'proposal_authors': authors, 'proposal_reject_form': FlaskForm() if can_review else None,
            'proposal_approval_forms': approval_forms,
            'proposal_reopen': f'catalogApproval{approval_id}' if approval_id is not None else
                               'catalogSuggestionDialog' if form is not None else None}


def _render_proposal_error(catalog, error, form=None, approval_form=None, approval_id=None):
    from apps import render_template
    from apps.catalogs.routes import _catalog_history, get_segment
    spec = CATALOGS[catalog]
    context = _proposal_context(catalog, form=form, approval_form=approval_form, approval_id=approval_id)
    context['proposal_error'] = error
    rows = _catalog_rows(spec)
    return render_template(f'catalogs/{catalog}.html', segment=get_segment(request), table=rows or None,
                           catalog_history=_catalog_history(spec.history), **context)


@blueprint.context_processor
def catalog_proposal_context():
    endpoint = (request.endpoint or '').removeprefix('catalogs_blueprint.')
    catalog = next((key for key, spec in CATALOGS.items() if (spec.endpoint or key) == endpoint), None)
    return _proposal_context(catalog)
