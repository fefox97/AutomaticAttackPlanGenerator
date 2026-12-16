"""Editing and versioning of published catalog entries."""
import hashlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from flask import abort, flash, redirect, request, url_for
from flask_security import auth_required, current_user
from flask_wtf import FlaskForm
from sqlalchemy import Boolean, Integer, JSON
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.datastructures import MultiDict
from wtforms import HiddenField
from wtforms.validators import InputRequired, Length, Regexp

from apps import db
from apps.catalogs import blueprint
from apps.databases.models import (AssetTypes, Attack, Capec, CapecThreatRel, CapecToolRel,
    CatalogRevision, MacmChecks, MethodologyCatalogue, PentestPhases, Protocols,
    ThreatCatalogue, ToolCatalogue, ToolPhaseRel)


@dataclass(frozen=True)
class Catalog:
    model: type
    pk: str
    title: str
    endpoint: str
    history: str
    groups: tuple
    delete_policy: str = 'allow'

    @property
    def fields(self):
        return tuple(c.name for c in self.model.__table__.columns if c.name != self.pk)


CATALOGS = {
    'asset-types': Catalog(AssetTypes, 'AssetTypeID', 'Name', 'asset_types', 'AssetTypesCatalog',
        ((AssetTypes, ('AssetTypeID',), 'Name'),)),
    'protocols': Catalog(Protocols, 'ProtocolID', 'Name', 'protocols', 'ProtocolsCatalog',
        ((Protocols, ('ProtocolID',), 'Name'),)),
    'methodologies': Catalog(MethodologyCatalogue, 'MID', 'Name', 'methodologies', 'MethodologyCatalog',
        ((MethodologyCatalogue, ('MID',), 'Name'),)),
    'macm-checks': Catalog(MacmChecks, 'ID', 'Name', 'macm_checks', 'MACMChecksCatalog',
        ((MacmChecks, ('ID',), 'Name'),), 'inactive'),
    'threat-catalog': Catalog(ThreatCatalogue, 'TID', 'Threat', 'threat_catalog', 'ThreatCatalog',
        ((ThreatCatalogue, ('TID',), 'Threat'), (CapecThreatRel, ('Capec_ID', 'TID'), None))),
    'tools': Catalog(ToolCatalogue, 'ToolID', 'Name', 'tools', 'ToolCatalog',
        ((ToolCatalogue, ('ToolID',), 'Name'), (PentestPhases, ('PhaseID',), 'PhaseName'),
         (CapecToolRel, ('ToolID', 'Capec_ID'), None), (ToolPhaseRel, ('ToolID', 'PhaseID'), None))),
}
ENDPOINTS = {f'catalogs_blueprint.{spec.endpoint}': key for key, spec in CATALOGS.items()}
THREAT_RISK_SCORE_FIELDS = frozenset({
    'EasyOfDiscovery',
    'EasyOfExploit',
    'Awareness',
    'IntrusionDetection',
    'LossOfConfidentiality',
    'LossOfIntegrity',
    'LossOfAvailability',
    'LossOfAccountability',
})
FIELD_LABELS = {'ExtendedName': 'Extended name', 'ISOLayer': 'ISO layer', 'Commento': 'Comment'}


class CatalogEntryForm(FlaskForm):
    entry_id = HiddenField(validators=[InputRequired(), Length(max=100)])
    revision = HiddenField(validators=[InputRequired(), Regexp(r'\A[0-9a-f]{64}\Z')])


def is_editor():
    return current_user.is_authenticated and current_user.has_role('editor')


def editorial_values(spec, row):
    values = {field: getattr(row, field) for field in spec.fields}
    if spec.model is ThreatCatalogue:
        values['CapecIDs'] = sorted(item.Capec_ID for item in CapecThreatRel.query.filter_by(TID=row.TID))
    return values


def revision_token(spec, row):
    payload = (getattr(row, spec.pk), editorial_values(spec, row), delete_reason(spec, row))
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def delete_reason(spec, row):
    if spec.delete_policy == 'locked':
        return 'Deletion is unavailable for entries that can be used by operational workflows.'
    if spec.delete_policy == 'inactive' and row.Activated is not False:
        return 'Only inactive MACM checks can be deleted.'
    return None


def persistent_delete_blocker(spec, row):
    """Reject deletion before any persisted references can cascade."""
    # A threat owns its association rows, not the linked CAPEC records.
    if spec.model is ToolCatalogue:
        references = (
            (Attack, 'ToolID', row.ToolID),
            (CapecToolRel, 'ToolID', row.ToolID),
            (ToolPhaseRel, 'ToolID', row.ToolID),
        )
    else:
        return None

    for model, column, identifier in references:
        if model.query.filter_by(**{column: identifier}).with_for_update().first() is not None:
            return 'This entry cannot be deleted while it has saved references.'
    return None


def row_action_data(spec, row):
    identifier = getattr(row, spec.pk)
    return {'id': identifier, 'name': getattr(row, spec.title) or str(identifier),
            'values': editorial_values(spec, row), 'revision': revision_token(spec, row),
            'delete_reason': delete_reason(spec, row)}


ID_RESERVATION_CATALOGS = frozenset({'asset-types', 'protocols', 'methodologies'})


def validate_suggested_id_change(catalog, original_id, new_id):
    if new_id == original_id or catalog not in ID_RESERVATION_CATALOGS:
        return
    try:
        from apps.catalogs.catalog_suggestions import is_catalog_id_reserved
    except ModuleNotFoundError as exc:
        # PEN-23 is supplied by development; never treat an unavailable check as clear.
        if exc.name != 'apps.catalogs.catalog_suggestions':
            raise
        raise ValueError('Catalog ID reservations are unavailable; the ID was not changed.') from exc
    if is_catalog_id_reserved(catalog, new_id):
        raise ValueError('This ID is reserved by a pending suggestion in this catalog.')


def field_info(spec):
    fields = []
    for col in spec.model.__table__.columns:
        if col.name == spec.pk:
            continue
        kind = ('asset' if (spec.model is ThreatCatalogue and col.name == 'Asset') or (spec.model is MethodologyCatalogue and col.name == 'AssetType') else
                'reference' if spec.model is ToolCatalogue and col.name in ('CapecID', 'PhaseID') else
                'json' if isinstance(col.type, JSON) else 'boolean' if isinstance(col.type, Boolean) else 'integer' if isinstance(col.type, Integer) else 'text')
        fields.append((col.name, FIELD_LABELS.get(col.name, col.name), kind, not col.nullable))
    if spec.model is ThreatCatalogue:
        fields.append(('CapecIDs', 'CAPEC IDs', 'reference', False))
    return fields


@blueprint.context_processor
def catalog_entry_action_context():
    key = ENDPOINTS.get(request.endpoint)
    if not key or not is_editor():
        return {'catalog_action_key': None}
    spec = CATALOGS[key]
    options = {}
    if spec.model in (ThreatCatalogue, MethodologyCatalogue):
        names = db.session.query(AssetTypes.Name).order_by(AssetTypes.Name).all()
        options['Asset' if spec.model is ThreatCatalogue else 'AssetType'] = [(name, name) for (name,) in names]
    if spec.model in (ThreatCatalogue, ToolCatalogue):
        capecs = db.session.query(Capec.Capec_ID, Capec.Name).order_by(Capec.Capec_ID).all()
        options['CapecIDs' if spec.model is ThreatCatalogue else 'CapecID'] = [(str(i), f'{i} — {name or chr(32)}') for i, name in capecs]
    if spec.model is ToolCatalogue:
        phases = db.session.query(PentestPhases.PhaseID, PentestPhases.PhaseName).order_by(PentestPhases.PhaseID).all()
        options['PhaseID'] = [(str(i), f'{i} — {name or chr(32)}') for i, name in phases]
    return {'catalog_reference_options': options, 'catalog_action_key': key, 'catalog_entry_form': CatalogEntryForm(formdata=None),
            'catalog_entry_actions_for': lambda row: row_action_data(spec, row),
            'catalog_action_fields': field_info(spec), 'catalog_id_is_text': spec.pk == 'TID',
            'catalog_editor_history': CatalogRevision.query.filter_by(Catalog=f'{spec.model.__tablename__}Editorial')
                .order_by(CatalogRevision.Version.desc()).limit(20).all()}


def validated_edit(key, spec, form_data):
    allowed = set(spec.fields) | {'entry_id', 'revision', 'csrf_token', 'new_entry_id'}
    if spec.model is ThreatCatalogue:
        allowed.add('CapecIDs')
    if set(form_data) - allowed:
        raise ValueError('The request contains unexpected fields.')
    updated = {}
    for field, label, kind, required in field_info(spec):
        submitted = form_data.getlist(field)
        if kind == 'reference':
            updated[field] = submitted or None
            continue
        if len(submitted) != 1:
            raise ValueError('Incomplete edit. Reopen the dialog and try again.')
        raw = submitted[0].strip()
        if not raw:
            if required:
                raise ValueError(f'{label} is required.')
            updated[field] = None
        elif kind == 'json':
            try:
                updated[field] = json.loads(raw)
            except ValueError as exc:
                raise ValueError(f'{label} must contain valid JSON.') from exc
        elif kind == 'boolean':
            if raw not in ('true', 'false'):
                raise ValueError(f'{label} must be true or false.')
            updated[field] = raw == 'true'
        elif kind == 'integer':
            if not re.fullmatch(r'-?[0-9]+', raw) or not -(2 ** 31) <= int(raw) < 2 ** 31:
                raise ValueError(f'{label} must be a valid integer.')
            score = int(raw)
            if key == 'threat-catalog' and field in THREAT_RISK_SCORE_FIELDS and not 0 <= score <= 9:
                raise ValueError(f'{label} must be an integer between 0 and 9.')
            updated[field] = score
        else:
            updated[field] = raw
        if field == 'Link' and raw:
            parsed = urlsplit(raw)
            if (any(ch.isspace() or ord(ch) < 32 or ch == '\\' for ch in raw)
                    or parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None):
                raise ValueError('Enter an absolute HTTP or HTTPS link.')
    return updated


def snapshot(spec):
    from apps.my_modules.utils import Utils
    result = {}
    for model, keys, _ in spec.groups:
        columns = [c for c in model.__table__.columns if c.name in keys or not c.primary_key]
        rows = db.session.query(*(getattr(model, c.name) for c in columns)).order_by(
            *(getattr(model, key) for key in keys)).with_for_update().all()
        result[model.__tablename__] = [Utils._catalog_history_json_value(dict(zip((c.name for c in columns), row))) for row in rows]
    return result


def record_change(spec, before, after, source):
    from apps.my_modules.utils import Utils
    groups = [(model, None, keys, label) for model, keys, label in spec.groups]
    last = CatalogRevision.query.filter_by(Catalog=spec.history).order_by(CatalogRevision.Version.desc()).with_for_update().first()
    version = last.Version if last else 0
    def record(state, previous, event, actor):
        nonlocal version
        version += 1
        db.session.add(CatalogRevision(Catalog=spec.history, Version=version, Snapshot=state,
            Actor=actor, Source=event, Changes=Utils._catalog_history_changes(previous, state, groups)))
    if last is None:
        record(before, {}, 'baseline', None)
    elif last.Snapshot != before:
        record(before, last.Snapshot or {}, 'outside_reload', None)
    record(after, before, source, current_user.username)


def checked_ids(value, model, key, label):
    if value is None:
        return []
    if not isinstance(value, list) or any(isinstance(v, bool) or not str(v).isdigit() for v in value):
        raise ValueError(f'{label} must be a JSON array of numeric IDs.')
    ids = [int(v) for v in value]
    if len(set(ids)) != len(ids):
        raise ValueError(f'{label} contains duplicate IDs.')
    found = {v for (v,) in db.session.query(key).filter(key.in_(ids)).all()}
    if set(ids) != found:
        raise ValueError(f'{label} contains unknown IDs.')
    return ids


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
        before = snapshot(spec)
        identifier = form.entry_id.data if spec.pk == 'TID' else int(form.entry_id.data)
        row = db.session.get(spec.model, identifier)
        if row is None:
            abort(404)
        if form.revision.data != revision_token(spec, row):
            raise ValueError('This entry changed since you opened the page. Review it and try again.')
        if operation == 'delete':
            reason = delete_reason(spec, row)
            if reason:
                raise ValueError(reason)
            if spec.model is AssetTypes:
                from apps.catalogs.asset_type_actions import _reference_blocker
                reason = _reference_blocker(row)
                if reason:
                    raise ValueError(reason)
            reason = persistent_delete_blocker(spec, row)
            if reason:
                raise ValueError(reason)
            db.session.delete(row)
        else:
            updated = validated_edit(catalog, spec, request.form)
            asset_field = 'Asset' if spec.model is ThreatCatalogue else 'AssetType' if spec.model is MethodologyCatalogue else None
            if asset_field and updated[asset_field] != getattr(row, asset_field):
                if (spec.model is ThreatCatalogue and not updated[asset_field]) or (updated[asset_field] is not None and not AssetTypes.query.filter_by(Name=updated[asset_field]).with_for_update().first()):
                    raise ValueError('Select an existing asset type.')
            if spec.model is ToolCatalogue:
                for field in ('CapecID', 'PhaseID'):
                    old = getattr(row, field)
                    selected = updated[field]
                    if old is not None and selected is not None and sorted(map(str, old)) == sorted(selected):
                        updated[field] = old
            ids = request.form.getlist('new_entry_id')
            if len(ids) != 1 or not ids[0].strip():
                raise ValueError('Enter a valid ID.')
            new_id = ids[0].strip()
            if spec.pk == 'TID':
                if len(new_id) > 100:
                    raise ValueError('ID is too long.')
            else:
                if not re.fullmatch(r'[0-9]{1,10}', new_id) or not 1 <= int(new_id) <= 2147483647:
                    raise ValueError('Enter a positive numeric ID.')
                new_id = int(new_id)
            if new_id != identifier and db.session.get(spec.model, new_id) is not None:
                raise ValueError('An entry with this ID already exists.')
            validate_suggested_id_change(catalog, identifier, new_id)
            if spec.model is AssetTypes:
                from apps.catalogs.asset_type_actions import AssetTypeEditForm, _reference_blocker
                values = MultiDict({**{k: '' if v is None else str(v) for k, v in updated.items()},
                                    'AssetTypeID': str(new_id), 'revision_key': form.revision.data})
                asset_form = AssetTypeEditForm(formdata=values, meta={'csrf': False})
                if not asset_form.validate():
                    raise ValueError('; '.join(f'{name}: {error}' for name, errors in asset_form.errors.items() for error in errors))
                if any(other.AssetTypeID != identifier and other.Name.strip().casefold() == updated['Name'].casefold()
                       for other in AssetTypes.query.all()):
                    raise ValueError('An asset type with this name already exists.')
                if new_id != identifier or any(updated[k] != getattr(row, k) for k in ('Name', 'PrimaryLabel', 'SecondaryLabel')):
                    reason = _reference_blocker(row)
                    if reason:
                        raise ValueError(reason)
            if new_id != identifier and spec.model is ThreatCatalogue and CapecThreatRel.query.filter_by(TID=identifier).first():
                raise ValueError('This ID cannot be changed while CAPEC links reference it.')
            if new_id != identifier and spec.model is ToolCatalogue and (
                Attack.query.filter_by(ToolID=identifier).first() or CapecToolRel.query.filter_by(ToolID=identifier).first()
                or ToolPhaseRel.query.filter_by(ToolID=identifier).first()):
                raise ValueError('This ID cannot be changed while attacks or catalog links reference it.')
            if new_id != identifier:
                setattr(row, spec.pk, new_id)
                db.session.flush()
            if spec.model is ToolCatalogue:
                capecs = checked_ids(updated['CapecID'], Capec, Capec.Capec_ID, 'CapecID')
                phases = checked_ids(updated['PhaseID'], PentestPhases, PentestPhases.PhaseID, 'PhaseID')
                for field in ('AllowedReportExtensions',):
                    if updated[field] is not None and (not isinstance(updated[field], list) or any(not isinstance(v, str) for v in updated[field])):
                        raise ValueError(f'{field} must be a JSON array of strings.')
                if updated['CapecID'] != row.CapecID:
                    CapecToolRel.query.filter_by(ToolID=identifier).delete(synchronize_session=False)
                    for value in capecs:
                        db.session.add(CapecToolRel(Capec_ID=value, ToolID=new_id))
                if updated['PhaseID'] != row.PhaseID:
                    ToolPhaseRel.query.filter_by(ToolID=identifier).delete(synchronize_session=False)
                    for value in phases:
                        db.session.add(ToolPhaseRel(ToolID=new_id, PhaseID=value))
            if spec.model is ThreatCatalogue:
                capecs = checked_ids(updated.pop('CapecIDs'), Capec, Capec.Capec_ID, 'CAPEC IDs')
                CapecThreatRel.query.filter_by(TID=identifier).delete(synchronize_session=False)
                for value in capecs:
                    db.session.add(CapecThreatRel(Capec_ID=value, TID=new_id))
            for field, value in updated.items():
                setattr(row, field, value)
            setattr(row, spec.pk, new_id)
        db.session.flush()
        after = snapshot(spec)
        if after == before:
            db.session.rollback()
            flash('Nothing changed.', 'info')
            return redirect(destination)
        record_change(spec, before, after, 'editor_delete' if operation == 'delete' else 'editor_edit')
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
