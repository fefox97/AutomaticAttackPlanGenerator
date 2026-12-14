

from flask import Blueprint

blueprint = Blueprint(
    'catalogs_blueprint',
    __name__,
    url_prefix='/catalogs',
)

from . import asset_type_actions  # Register catalog editor routes.
