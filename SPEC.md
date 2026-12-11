# Project Resume Spec

## Current State

This project is paused. It currently uses Poetry via `pyproject.toml` and `poetry.lock`, with a Poetry-managed virtualenv cached outside the repository.

## Resume Direction

When work resumes, migrate the project away from Poetry and use a raw Python `venv` plus `pip` workflow instead.

## Migration Requirements

- Preserve the dependency intent from `pyproject.toml` and `poetry.lock` before removing Poetry-specific configuration.
- Create a local virtual environment with Python 3.10 or a newer deliberate target.
- Replace Poetry install/run instructions with direct `python -m venv`, `python -m pip install`, and plain Python command usage.
- Prefer a `requirements.txt` or split `requirements*.txt` files if pinned dependencies are still needed.
- Do not recreate or depend on Poetry-managed virtualenvs under `~/Library/Caches/pypoetry`.

## Cleanup Note

The old Poetry cache and virtualenv are disposable and may be deleted. They should be recreated only through the new `venv` + `pip` workflow.
