#!/usr/bin/env python3
"""Dispatch the cluster sampler by geom_version.

Template blocks carry `geom_version`: 7 is the v30.1 scatter sampler
(geometry_v301), 8 is the compact bounded sampler (geometry_v8), 9 is the
fragment-mode compact sampler (geometry_v9: independent molecules at a vdW
separation, v8 elsewhere). Every caller
(master templates, chain verification, the worker client) goes through this
module, so an old v7 block keeps its draw and a v8 block gets the compact one.
"""

from __future__ import annotations

from typing import Any

from . import consensus, geometry_v8, geometry_v9, geometry_v301
from .template import template_geometry_version


def module_for(geom_version) -> Any:
    """The sampler module of one geometry version."""
    try:
        gv = int(geom_version)
    except (TypeError, ValueError):
        gv = -1
    if gv == consensus.GEOM_VERSION_V301:
        return geometry_v301
    if gv == consensus.GEOM_VERSION_V8:
        return geometry_v8
    if gv == consensus.GEOM_VERSION_V9:
        return geometry_v9
    raise ValueError(f"unsupported geometry version {geom_version!r}")


def module_for_template(template: dict) -> Any:
    return module_for(template_geometry_version(template))


def module_for_header(header: dict) -> Any:
    """Sampler of a header: missing geom_version means legacy v30.1 (7)."""
    gv = (header or {}).get("geom_version")
    if gv is None:
        gv = consensus.GEOM_VERSION_V301
    return module_for(gv)


def expected_template_geometry(template: dict):
    """(species, coordinates) a template must draw, by its geometry version."""
    return module_for_template(template).expected_template_geometry(template)


def template_geometry_problems(template: dict, geometry, species,
                               *, tol=None) -> list:
    mod = module_for_template(template)
    if tol is None:
        return mod.template_geometry_problems(template, geometry, species)
    return mod.template_geometry_problems(template, geometry, species, tol=tol)


def expected_header_geometry(header: dict):
    """Coordinates a block must have: the draw of its template hash."""
    return module_for_header(header).expected_header_geometry(header)


def expected_header_species(header: dict) -> list:
    return module_for_header(header).expected_header_species(header)


def geometry_for_header(header: dict):
    return expected_header_geometry(header)


def species_for_header(header: dict) -> list:
    return expected_header_species(header)


def draw_diameter(points) -> float:
    """Cluster diameter of a draw (same rule for every sampler)."""
    return geometry_v301.draw_diameter(points)


def check_coords(coords, n_atoms: int, min_distance: float):
    """Cheap shape/finiteness/min-distance check (version independent)."""
    return geometry_v301.check_coords(coords, n_atoms, min_distance)


def can_draw(n_atoms: int, dim: int, cfg: dict, geom_version=None) -> bool:
    """Can this composition/size/dim be drawn? (v8 probes chemistry; v7 yes)"""
    gv = (consensus.GEOM_VERSION_V301 if geom_version is None
          else int(geom_version))
    if gv in (consensus.GEOM_VERSION_V8, consensus.GEOM_VERSION_V9):
        return module_for(gv).can_draw(int(n_atoms), int(dim), cfg)
    return True


def draw_from_species(seed: int, species, dim: int = 3,
                      geom_version=None):
    gv = (consensus.GEOM_VERSION_V301 if geom_version is None
          else int(geom_version))
    return module_for(gv).draw_from_species(seed, species, dim)
