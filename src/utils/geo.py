from django.contrib.gis.geos import MultiPolygon, Polygon
import h3


def geojson_to_h3_shape(geometry: dict):
    if isinstance(geometry, Polygon):
        exterior = [(y, x) for x, y in geometry.exterior_ring.coords]

        holes = [
            [(y, x) for x, y in geometry[i].coords]
            for i in range(1, len(geometry))  # interior rings
        ]

        return h3.LatLngPoly(exterior, *holes)

    elif isinstance(geometry, MultiPolygon):
        polygons = []

        for poly in geometry:
            exterior = [(y, x) for x, y in poly.exterior_ring.coords]

            holes = [
                [(y, x) for x, y in poly[i].coords]
                for i in range(1, len(poly))
            ]

            polygons.append(h3.LatLngPoly(exterior, *holes))

        return h3.LatLngMultiPoly(*polygons)

    else:
        raise ValueError(f"Unsupported geometry type: {type(geometry)}")


class TooManyCells(ValueError):
    """The region has more cells than allowed."""


def geometry_to_cells(geometry, resolution: int, max_cells: int | None = None) -> list[str]:
    """
    The H3 cells of a Polygon or MultiPolygon at a resolution.

    Raises TooManyCells if there are more than max_cells. Regions far over it are rejected from an estimate, without
    computing their cells (the whole world has 14 million at resolution 6).
    """
    h3_shape = geojson_to_h3_shape(geometry)
    if max_cells is not None:
        # Each cell has about 7 children: counting the cells 2 resolutions coarser is within 1% for big regions
        coarser = min(2, resolution)
        estimate = len(h3.polygon_to_cells(h3shape=h3_shape, res=resolution - coarser)) * 7 ** coarser
        if estimate > 2 * max_cells:
            raise TooManyCells(f'The region has about {estimate} cells at resolution {resolution}, and the maximum is '
                               f'{max_cells}. Use a smaller region.')
    cells = list(h3.polygon_to_cells(h3shape=h3_shape, res=resolution))
    if max_cells is not None and len(cells) > max_cells:
        raise TooManyCells(f'The region has {len(cells)} cells at resolution {resolution}, and the maximum is '
                           f'{max_cells}. Use a smaller region.')
    return cells
