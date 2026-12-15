"""Editor-only updates to published Asset Types (PEN-25)."""
from flask_wtf import FlaskForm
from sqlalchemy import func
from wtforms import IntegerField, HiddenField, StringField, TextAreaField
from wtforms.validators import InputRequired, Length, NumberRange, Optional, Regexp, ValidationError

from apps import db
from apps.databases.models import App, Macm, MethodologyCatalogue, ThreatCatalogue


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
    if MethodologyCatalogue.query.filter(
        func.lower(func.trim(MethodologyCatalogue.AssetType)) == name
    ).first():
        return 'This asset type is referenced by a methodology.'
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
