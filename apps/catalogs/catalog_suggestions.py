"""Shared proposal queue and per-catalog reservations (PEN-23)."""
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from flask import abort, flash, redirect, request, url_for
from flask_security import auth_required, current_user
from flask_wtf import FlaskForm
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError
from wtforms import StringField, TextAreaField
from wtforms.validators import InputRequired, Length, Optional

from apps import db
from apps.authentication.models import Users
from apps.catalogs import blueprint
from apps.databases.models import (AssetTypeSuggestion, CatalogRevision,
    CatalogSuggestionReservation, MethodologyCatalogue, Protocols)


@dataclass(frozen=True)
class Catalog:
    model: type
    pk: str
    history: str
    singular: str
    fields: tuple


CATALOGS = {
    'protocols': Catalog(Protocols, 'ProtocolID', 'ProtocolsCatalog', 'protocol',
        ('Name', 'ExtendedName', 'Description', 'ISOLayer', 'Relationship', 'Ports')),
    'methodologies': Catalog(MethodologyCatalogue, 'MID', 'MethodologyCatalog', 'methodology',
        ('Name', 'AssetType', 'Description', 'Link')),
}
ENTRY_KEYS = {'asset-types': 'AssetTypeID', **{key: spec.pk for key, spec in CATALOGS.items()}}
LABELS = {'ExtendedName': 'Extended name', 'AssetType': 'Asset type', 'ISOLayer': 'ISO layer'}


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
        limit = 4000 if key == 'Description' else 1024 if key == 'Link' else 255
        field_type = TextAreaField if key == 'Description' else StringField
        fields[key] = field_type(LABELS.get(key, key), filters=[_trim], validators=[
            InputRequired() if key == 'Name' else Optional(), Length(max=limit),
        ])
    return type('CatalogProposalForm', (FlaskForm,), fields)


FORMS = {key: catalog_form_type(spec) for key, spec in CATALOGS.items()}


def _valid_payload(form, spec, entry_id):
    if not form.validate_on_submit() or set(request.form) != {field.name for field in form}:
        raise ValueError('Check the proposal fields and reopen the form if it expired.')
    if any(len(request.form.getlist(field.name)) != 1 for field in form):
        raise ValueError('The proposal contains repeated fields.')
    payload = {field: getattr(form, field).data or None for field in spec.fields}
    if payload.get('Link'):
        link = payload['Link']
        parsed = urlsplit(link)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
                or any(c.isspace() or c == chr(92) or ord(c) < 32 for c in link)):
            raise ValueError('Enter an absolute HTTP or HTTPS link.')
    return {spec.pk: entry_id, **payload}


def _catalog_rows(spec, lock=False):
    query = spec.model.query.order_by(getattr(spec.model, spec.pk))
    return (query.with_for_update() if lock else query).all()


def _next_id(spec, rows, pending):
    latest = max([0] + [getattr(row, spec.pk) for row in rows] + [s.payload[spec.pk] for s in pending])
    if latest >= 2147483647:
        raise ValueError('No more IDs are available.')
    return latest + 1


def _check_name(payload, rows):
    if any((row.Name or '').strip().casefold() == payload['Name'].casefold() for row in rows):
        raise ValueError('An entry with this name already exists.')


def _publish(spec, rows, payload):
    from apps.my_modules.utils import Utils
    table = spec.model.__tablename__
    keys = (spec.pk, *spec.fields)
    before = {table: [{key: getattr(row, key) for key in keys} for row in rows]}
    after = {table: sorted(before[table] + [payload], key=lambda row: row[spec.pk])}
    last = CatalogRevision.query.filter_by(Catalog=spec.history).order_by(
        CatalogRevision.Version.desc()).with_for_update().first()
    version = last.Version if last else 0
    def record(state, previous, source, actor):
        nonlocal version
        version += 1
        db.session.add(CatalogRevision(Catalog=spec.history, Version=version, Snapshot=state,
            Source=source, Actor=actor, Changes=Utils._catalog_history_changes(
                previous, state, [(spec.model, None, (spec.pk,), 'Name')])))
    if last is None:
        record(before, {}, 'baseline', None)
    elif last.Snapshot != before:
        record(before, last.Snapshot or {}, 'outside_reload', None)
    db.session.add(spec.model(**payload))
    record(after, before, 'suggestion_approved', str(current_user.id))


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
    target = url_for(f'.{catalog}')
    try:
        rows = _catalog_rows(spec, lock=True)
        pending = pending_suggestions(catalog).with_for_update().all()
        entry_id = _next_id(spec, rows, pending)
        payload = _valid_payload(FORMS[catalog](), spec, entry_id)
        _check_name(payload, rows)
        reserve_id(catalog, entry_id)
        db.session.add(AssetTypeSuggestion(payload={**payload, '_catalog': catalog},
                                           proposed_by=current_user.id))
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'catalog-suggestion-warning')
        return redirect(target)
    except SQLAlchemyError:
        db.session.rollback()
        flash('No proposal was saved. Reopen the form and try again.', 'catalog-suggestion-warning')
        return redirect(target)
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
    target = url_for(f'.{catalog}')
    try:
        rows = _catalog_rows(spec, lock=True)
        suggestion = catalog_suggestions(catalog).filter_by(id=suggestion_id).with_for_update().first()
        if suggestion is None:
            abort(404)
        if suggestion.status != 'pending':
            raise ValueError('This suggestion has already been reviewed.')
        entry_id = suggestion.payload[spec.pk]
        if decision == 'approve':
            payload = _valid_payload(FORMS[catalog](prefix=f'review-{suggestion.id}-'), spec, entry_id)
            if any(getattr(row, spec.pk) == entry_id for row in rows):
                raise ValueError('This ID is already in use. No entry was published.')
            _check_name(payload, rows)
            _publish(spec, rows, payload)
        elif not FlaskForm().validate_on_submit():
            abort(400)
        suggestion.status = 'approved' if decision == 'approve' else 'rejected'
        suggestion.reviewed_at = datetime.utcnow()
        suggestion.reviewed_by = current_user.id
        release_id(catalog, entry_id)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'catalog-suggestion-warning')
        return redirect(target)
    except SQLAlchemyError:
        db.session.rollback()
        flash('No changes were saved. Reload the page and try again.', 'catalog-suggestion-warning')
        return redirect(target)
    flash('Suggestion approved.' if decision == 'approve' else 'Suggestion rejected.',
          'catalog-suggestion-success')
    return redirect(target)


@blueprint.context_processor
def catalog_proposal_context():
    catalog = (request.endpoint or '').removeprefix('catalogs_blueprint.')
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
    return {'proposal_catalog': catalog, 'proposal_spec': spec, 'proposal_next_id': next_id,
            'proposal_form': FORMS[catalog]() if can_suggest else None,
            'proposal_pending': pending if can_review else (), 'proposal_review': can_review,
            'proposal_authors': authors, 'proposal_reject_form': FlaskForm() if can_review else None,
            'proposal_approval_forms': {s.id: FORMS[catalog](prefix=f'review-{s.id}-', data=s.payload)
                                        for s in pending} if can_review else {}}
