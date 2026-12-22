"""
Tests the cells of a region (geometry_to_cells).
"""
from unittest.mock import patch

import h3
import pytest
from django.contrib.gis.geos import Polygon

from src.utils.geo import TooManyCells, geometry_to_cells


def box(lat, lng, d_lat, d_lng):
    return Polygon(((lng - d_lng, lat - d_lat), (lng + d_lng, lat - d_lat), (lng + d_lng, lat + d_lat),
                    (lng - d_lng, lat + d_lat), (lng - d_lng, lat - d_lat)))


REGION = box(40.4, -3.7, 0.5, 0.5)
N_CELLS = len(h3.polygon_to_cells(h3.LatLngPoly(
    [(lat, lng) for lng, lat in REGION.exterior_ring.coords]), 6))


def test_cells():
    cells = geometry_to_cells(REGION, 6)
    assert len(cells) == N_CELLS > 0
    assert all(h3.get_resolution(cell) == 6 for cell in cells)


def test_limit_is_included():
    assert len(geometry_to_cells(REGION, 6, max_cells=N_CELLS)) == N_CELLS


def test_over_the_limit():
    with pytest.raises(TooManyCells, match=f'has {N_CELLS} cells at resolution 6, and the maximum is {N_CELLS - 1}'):
        geometry_to_cells(REGION, 6, max_cells=N_CELLS - 1)


def test_far_over_the_limit_is_rejected_without_computing_the_cells():
    # About 813,000 cells at resolution 6: only the cells of resolution 4 are computed for the estimate
    with patch('src.utils.geo.h3.polygon_to_cells', wraps=h3.polygon_to_cells) as polygon_to_cells:
        with pytest.raises(TooManyCells, match='has about'):
            geometry_to_cells(box(0, 0, 80, 170), 6, max_cells=200_000)
    assert [call.kwargs['res'] for call in polygon_to_cells.call_args_list] == [4]


@pytest.mark.parametrize('resolution', [0, 1])
def test_low_resolutions(resolution):
    # There are no resolutions 2 levels coarser
    world = box(0, 0, 80, 170)
    assert len(geometry_to_cells(world, resolution, max_cells=10_000)) > 0
