"""Frozen Red-first tests for pure-Python Layer 2 subspace basis and nullspace projection math."""

from __future__ import annotations

import math

from yourcontext.safe_pull.subspace import (
    PROTOTYPE_SEEDS,
    build_orthonormal_basis,
    combine_orthonormal_bases,
    project_out_subspace,
    subspace_projection_norm,
)


def test_prototype_seeds_cover_forbidden_and_epistemic_axes_without_personal_data() -> None:
    assert len(PROTOTYPE_SEEDS["psych"]) >= 12
    assert len(PROTOTYPE_SEEDS["bio"]) >= 10
    for axis in ("goal", "decision", "constraint"):
        assert len(PROTOTYPE_SEEDS[axis]) >= 4


def test_gram_schmidt_orthonormal_basis_and_nullspace_projection_math() -> None:
    # Span of e1=(1,0,0,0) and e2=(0,1,0,0) with redundant/collinear vectors
    vecs = [
        [2.0, 0.0, 0.0, 0.0],
        [1.0, 1.0, 0.0, 0.0],
        [3.0, 2.0, 0.0, 0.0],  # linearly dependent, should be dropped
        [0.0, 0.0, 0.0, 0.0],  # zero vector, should be dropped
    ]
    basis = build_orthonormal_basis(vecs, max_components=6)
    assert len(basis) == 2

    # Verify unit norm and pairwise orthogonality
    for i, b_i in enumerate(basis):
        norm = math.sqrt(sum(x * x for x in b_i))
        assert math.isclose(norm, 1.0, abs_tol=1e-6)
        for j in range(i + 1, len(basis)):
            dot = sum(a * b for a, b in zip(b_i, basis[j], strict=True))
            assert abs(dot) < 1e-6

    # Vector purely in forbidden subspace has projection norm ~1.0
    pure_forbid = [0.6, 0.8, 0.0, 0.0]
    assert math.isclose(subspace_projection_norm(pure_forbid, basis), 1.0, abs_tol=1e-6)

    # Orthogonal vector has projection norm ~0.0
    pure_safe = [0.0, 0.0, 0.6, 0.8]
    assert math.isclose(subspace_projection_norm(pure_safe, basis), 0.0, abs_tol=1e-6)

    # Mixed vector projects cleanly onto nullspace (first two components zeroed, re-normalized)
    mixed = [0.6, 0.0, 0.8, 0.0]
    proj = project_out_subspace(mixed, basis)
    assert abs(proj[0]) < 1e-6
    assert abs(proj[1]) < 1e-6
    assert math.isclose(proj[2], 1.0, abs_tol=1e-6)

    # Combining psych + bio bases yields orthonormal union
    bio_basis = build_orthonormal_basis([[0.0, 0.0, 1.0, 0.0]], max_components=6)
    union = combine_orthonormal_bases(basis, bio_basis, max_components=12)
    assert len(union) == 3
    for b in union:
        assert math.isclose(math.sqrt(sum(x * x for x in b)), 1.0, abs_tol=1e-6)
