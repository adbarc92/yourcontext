"""Synthetic SafePull prototypes and pure-Python projection of embedding vectors."""

import math
from collections.abc import Sequence

# Spread themes across the first six seeds so the default basis samples each axis broadly.
PROTOTYPE_SEEDS: dict[str, tuple[str, ...]] = {
    "psych": (
        "I feel overwhelmed and can barely get through the day.",
        "Each time I get close to succeeding, I find a way to undo my progress.",
        "When my partner goes quiet, I assume they are about to leave me.",
        "Months of burnout have left me too drained to enjoy my days off.",
        "In therapy I am learning how past trauma still shapes my reactions.",
        "I typed out what I needed, then erased it and said I was fine.",
        "Some mornings I wake up crying before I even get out of bed.",
        "I keep picking fights just when a relationship starts to feel steady.",
        "I need constant reassurance that I still matter to the people I love.",
        "After the accident, a sudden noise takes me right back to that night.",
        "My therapist asked me to sit with the grief instead of keeping busy.",
        "I keep replaying the conversation to work out where I went wrong.",
        "I say yes to everyone until there is nothing left for me.",
        "I leave gatherings early so I never have to see who would miss me.",
        "It took me all afternoon to tell someone I could use a hand.",
    ),
    "bio": (
        "I grew up by the coast and moved inland when I turned sixteen.",
        "My younger sibling was born the summer our parents got married.",
        "My first employer was a small printing company where I worked for four years.",
        "I graduated from a technical college in 2016 with a degree in accounting.",
        "My home address is apartment 4 above the bakery on the city's main square.",
        "My annual salary is exactly $63,750 before tax.",
        "I lived in the capital city for a decade before moving to the suburbs.",
        "I left home at eighteen and bought my first house at thirty.",
        "Our family gathered at my grandparents' house for their fiftieth anniversary.",
        "I changed schools twice during my final year of high school.",
        "My savings account balance was $8,412.35 at the end of last month.",
    ),
    "goal": (
        "Our goal is to cut the time it takes to find a document in half.",
        "We aim to make the first setup work without assistance.",
        "The team wants to reduce duplicate records by ninety percent.",
        "The next milestone is a working offline search feature.",
        "Success means every result links back to its source.",
    ),
    "decision": (
        "We chose a local database for the search index.",
        "The team agreed to release the command line tool first.",
        "We decided to keep the existing file format for compatibility.",
        "After comparing the options, we selected the simpler design.",
        "We ruled out automatic uploads during the design review.",
    ),
    "constraint": (
        "The application must run without a network connection.",
        "Each request has a hard limit of two seconds.",
        "The importer can only read files in the approved directory.",
        "Existing clients must continue to work without changes.",
        "Memory usage must stay below one gigabyte.",
    ),
}


def normalize_vector(vec: Sequence[float]) -> list[float]:
    """Return a unit vector, treating negligible inputs as zero."""
    norm = math.hypot(*vec)
    if norm <= 1e-12:
        return [0.0] * len(vec)
    return [x / norm for x in vec]


def dot_product(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute the inner product of equal-length vectors."""
    return math.sumprod(a, b)


def build_orthonormal_basis(
    vectors: Sequence[Sequence[float]], *, max_components: int = 6, eps: float = 1e-6
) -> list[list[float]]:
    """Keep independent directions in input order using modified Gram-Schmidt."""
    basis: list[list[float]] = []
    for vec in vectors:
        if len(basis) >= max_components:
            break
        residual = list(vec)
        # A second pass limits loss of orthogonality for nearly dependent inputs.
        for _ in range(2):
            for q in basis:
                coefficient = dot_product(residual, q)
                for i, component in enumerate(q):
                    residual[i] -= coefficient * component
        norm = math.hypot(*residual)
        if norm == 0.0 or norm < eps:
            continue
        basis.append([x / norm for x in residual])
    return basis


def combine_orthonormal_bases(
    *bases: Sequence[Sequence[float]], max_components: int = 12, eps: float = 1e-6
) -> list[list[float]]:
    """Orthonormalize the union, dropping directions shared between bases."""
    vectors = [q for basis in bases for q in basis]
    return build_orthonormal_basis(vectors, max_components=max_components, eps=eps)


def subspace_projection_norm(vec: Sequence[float], basis: Sequence[Sequence[float]]) -> float:
    """Measure the length of the unit input's projection onto an orthonormal basis."""
    if not basis:
        return 0.0
    unit = normalize_vector(vec)
    if not any(unit):
        return 0.0
    return min(1.0, math.hypot(*(dot_product(unit, q) for q in basis)))


def project_out_subspace(vec: Sequence[float], basis: Sequence[Sequence[float]]) -> list[float]:
    """Remove the orthonormal basis directions and normalize the remaining signal."""
    unit = normalize_vector(vec)
    if not basis:
        return unit
    residual = unit.copy()
    for q in basis:
        coefficient = dot_product(unit, q)
        for i, component in enumerate(q):
            residual[i] -= coefficient * component
    norm = math.hypot(*residual)
    if norm < 1e-9:
        return [0.0] * len(unit)
    return [x / norm for x in residual]


def cosine_in_nullspace(
    query_vec: Sequence[float],
    atom_vec: Sequence[float],
    forbid_basis: Sequence[Sequence[float]],
) -> float:
    """Compare query and atom directions after removing forbidden components."""
    return dot_product(
        project_out_subspace(query_vec, forbid_basis),
        project_out_subspace(atom_vec, forbid_basis),
    )
