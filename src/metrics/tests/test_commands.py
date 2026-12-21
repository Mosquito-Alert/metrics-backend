from io import StringIO

import pytest
from django.core.management import call_command

from src.metrics import models

from .test_metric_groups_and_coverage import CELLS, create_metric


def run(*args):
    out, err = StringIO(), StringIO()
    call_command('create_spatial_dimensions', *args, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


@pytest.mark.django_db
class TestCreateSpatialDimensions:
    def test_creates_the_cells_of_the_file(self, tmp_path):
        metric = create_metric()
        path = tmp_path / 'cells.csv'
        path.write_text('h3_index,other\n' + ''.join(f'{cell},x\n' for cell in CELLS))

        out, _ = run(str(metric.id), str(path))

        assert f'Successfully created {len(CELLS)} spatial dimensions' in out
        assert sorted(metric.spatial_dimensions.values_list('h3_index', flat=True)) == CELLS

    @pytest.mark.parametrize('header, bad_cell', [
        ('h3_index', 'nothex'),
        ('h3_index', '8a2a1072b59ffff'),  # resolution 10, the metric is 6
        ('cell', CELLS[1]),  # no h3_index column
    ])
    def test_invalid_cells_create_nothing(self, tmp_path, header, bad_cell):
        """A valid cell followed by an invalid one: nothing is created."""
        metric = create_metric()
        path = tmp_path / 'cells.csv'
        path.write_text(f'{header}\n{CELLS[0]}\n{bad_cell}\n')

        _, err = run(str(metric.id), str(path))

        assert 'Failed to create spatial dimensions' in err
        assert not metric.spatial_dimensions.exists()

    def test_unreadable_file(self, tmp_path):
        metric = create_metric()
        _, err = run(str(metric.id), str(tmp_path / 'missing.csv'))
        assert 'Failed to read CSV file' in err
        assert not models.MetricSpatialDimension.objects.exists()
