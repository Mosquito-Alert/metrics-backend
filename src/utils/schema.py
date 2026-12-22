"""OpenAPI schemas, for fields that drf-spectacular can't describe by itself."""

_POLYGON_RINGS = {
    'type': 'array',
    'description': 'The exterior ring, then the holes. A ring is a closed list of [longitude, latitude] positions.',
    'items': {'type': 'array', 'minItems': 4, 'items': {'type': 'array', 'minItems': 2, 'items': {'type': 'number'}}},
}
_POLYGON_SCHEMA = {
    'type': 'object',
    'title': 'Polygon',
    'properties': {'type': {'type': 'string', 'enum': ['Polygon']}, 'coordinates': _POLYGON_RINGS},
    'required': ['type', 'coordinates'],
}
_MULTIPOLYGON_SCHEMA = {
    'type': 'object',
    'title': 'MultiPolygon',
    'properties': {
        'type': {'type': 'string', 'enum': ['MultiPolygon']},
        'coordinates': {'type': 'array', 'description': 'The rings of each polygon.', 'items': _POLYGON_RINGS},
    },
    'required': ['type', 'coordinates'],
}

# A GeoJSON Polygon or MultiPolygon
AREA_GEOMETRY_SCHEMA = {
    'oneOf': [_POLYGON_SCHEMA, _MULTIPOLYGON_SCHEMA],
    'example': {
        'type': 'Polygon',
        'coordinates': [[[-3.8, 40.3], [-3.6, 40.3], [-3.6, 40.5], [-3.8, 40.5], [-3.8, 40.3]]],
    },
}
