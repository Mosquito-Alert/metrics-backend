from django.urls import reverse
from drf_spectacular.drainage import GENERATOR_STATS
from drf_spectacular.generators import SchemaGenerator


def test_schema_excludes_version_prefix():
    schema = SchemaGenerator().get_schema(public=True)

    assert reverse('redoc') == '/api/v2/'
    assert reverse('metrics:metrics-list') == '/api/v2/metrics/'
    assert schema['servers'][0]['url'].rstrip('/').endswith('/api/v2')
    assert all(not path.startswith(('/api/', '/v2/')) for path in schema['paths'])

    operation = schema['paths']['/metrics/']['get']
    assert operation['tags'] == ['metrics']
    assert operation['operationId'] == 'metrics_list'

    for path in schema['paths'].values():
        for operation in path.values():
            assert 'v2' not in operation.get('tags', [])
            assert not operation['operationId'].startswith('v2_')


def test_schema_has_no_warnings_or_errors():
    # A warning or error means a part of the API that the SDK gets wrong, e.g. an untyped field or response
    GENERATOR_STATS.reset()
    SchemaGenerator().get_schema(public=True)
    assert not GENERATOR_STATS, (GENERATOR_STATS._warn_cache, GENERATOR_STATS._error_cache)


def test_task_status_response():
    schema = SchemaGenerator().get_schema(public=True)

    response = schema['paths']['/tasks/{id}/status/']['get']['responses']['200']
    assert response['content']['application/json']['schema'] == {'$ref': '#/components/schemas/TaskStatus'}
    assert set(schema['components']['schemas']['TaskStatus']['properties']) == {
        'task_id', 'status', 'ready', 'successful', 'result', 'error'}
    assert set(schema['components']['schemas']['TaskError']['properties']) == {'type', 'detail'}


def test_geometry_is_a_polygon_or_multipolygon():
    schema = SchemaGenerator().get_schema(public=True)

    geometry = schema['components']['schemas']['GeoJSONModelRequest']['properties']['geometry']
    assert [option['properties']['type']['enum'] for option in geometry['oneOf']] == [['Polygon'], ['MultiPolygon']]
    assert geometry['example']['type'] == 'Polygon'


def test_h3_index_is_a_hexadecimal_string():
    schema = SchemaGenerator().get_schema(public=True)

    h3_index = schema['components']['schemas']['MetricValue']['properties']['h3_index']
    assert h3_index['type'] == 'string'
    assert 'hexadecimal' in h3_index['description'] and 'bigInt' not in h3_index['description']


def test_aggregations_publish_the_rate_limit():
    schema = SchemaGenerator().get_schema(public=True)

    for path, method in [('/metrics/{id}/values/aggregate_by_time/', 'post'),
                         ('/metrics/{id}/values/aggregate_by_cell/', 'get')]:
        assert '429' in schema['paths'][path][method]['responses']
    assert '429' not in schema['paths']['/metrics/{id}/values/']['get']['responses']
