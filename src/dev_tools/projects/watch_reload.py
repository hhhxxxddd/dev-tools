"""Adopt watch filters without preparing, building or signalling a running service."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..i18n import message
from ..runtimes.platforms.locking import operation_lock
from .build_freshness import build_inputs
from .config import CONFIG_NAME, load_project
from .impact import unchanged_dependencies, watch_only_change
from .models import ProjectError, ProjectSpec
from .monitoring import file_snapshot, matches_filter, skipped_directory
from .planning import fingerprint


def _covers(policy, roots, name):
    path = Path(name)
    if not matches_filter(name, path.suffix, policy):
        return False
    if path in roots:
        return True
    # Explicit roots can be below an otherwise skipped directory. Match the
    # snapshot walk from the nearest declared ancestor, not just a prefix.
    for parent in path.parents:
        if parent in roots:
            return True
        if skipped_directory(parent.name):
            break
    return False


def _rebase(old, new, baseline, first, source, workspace):
    # Keep old timestamps (and absences) on the intersection. Do not turn a
    # deletion into an unwatch, or a scope expansion into a mass creation.
    old_roots = set(map(Path, old.watch))
    new_roots = set(map(Path, new.watch))
    result = {name: value for name, value in baseline.items() if _covers(new, new_roots, name)}
    for name in first.keys() | workspace.keys():
        if name == CONFIG_NAME or _covers(old, old_roots, name):
            continue
        if first.get(name) == source.get(name):
            # rsync and native filesystems can have different timestamp precision.
            if name in workspace:
                result[name] = workspace[name]
        elif name in first:
            result[name] = first[name]
    result.pop(CONFIG_NAME, None)
    if CONFIG_NAME in workspace:
        result[CONFIG_NAME] = workspace[CONFIG_NAME]
    return result


@dataclass
class WatchUpdate:
    revision: str
    spec: ProjectSpec
    first: dict

    @classmethod
    def observe(cls, engine, state, revision, pending=None):
        spec = load_project(engine.binding.source, engine.binding.environment)
        if not watch_only_change(state.get("last_project"), spec.raw):
            return None
        if pending and pending.spec.builds == spec.builds:
            return cls(revision, spec, pending.first)
        first = {p.service: file_snapshot(engine.binding.source, p) for p in spec.builds}
        if pending:
            # A second config save during debounce must not consume edits in
            # paths already observed under the first candidate.
            old = {p.service: p for p in pending.spec.builds}
            for policy in spec.builds:
                name = policy.service
                files = first[name]
                first[name] = _rebase(old[name], policy, pending.first[name], files, files, files)
        return cls(revision, spec, first)

    def apply(self, engine, intent, snapshots, initial_stale):
        """Return new monitor baselines, or None for ordinary preparation."""
        binding = engine.binding
        with operation_lock(binding.state):
            state = engine.state()
            if (
                engine.intent() != intent
                or intent.get("build_paused")
                or state.get("last_project") != engine.spec.raw
            ):
                raise ProjectError(message("another project operation is in progress"))
            # An older controller may have rejected exactly this edit before
            # preparing. Other failures still require the normal recovery path.
            error = state.get("maintenance_error") or {}
            if (
                state.get("recovery")
                or (error and error.get("source") != "close {name} before project preparation")
                or not watch_only_change(state.get("last_project"), self.spec.raw)
            ):
                return None
            metadata = {}
            if (
                fingerprint(binding, spec=self.spec, metadata=metadata) != self.revision
                or load_project(binding.source, binding.environment).raw != self.spec.raw
            ):
                raise ProjectError(message("project declarations changed during prepare"))
            if not unchanged_dependencies(binding, state, metadata):
                return None
            if binding.source != binding.workspace:
                engine.backend.sync(self.spec)
            inputs = build_inputs(self.spec, binding, engine.executor)
            previous = {p.service: p for p in engine.spec.builds}
            current = {}
            rebased = {}
            for policy in self.spec.builds:
                name = policy.service
                files = current[name] = file_snapshot(binding.workspace, policy)
                source = (
                    files
                    if binding.source == binding.workspace
                    else file_snapshot(binding.source, policy)
                )
                rebased[name] = _rebase(
                    previous[name], policy, snapshots[name], self.first[name], source, files
                )
            if fingerprint(binding, spec=self.spec) != self.revision or engine.intent() != intent:
                raise ProjectError(message("project declarations changed during prepare"))
            # Leave built_inputs, artifact generations and service intent intact.
            # Don't suppress edits that are still waiting for the watch loop.
            observed = {
                k: v
                for k, v in inputs.items()
                if k not in initial_stale
                and current[k] == rebased[k]
                and v != (state.get("built_inputs") or {}).get(k)
            }
            engine.save(
                last_project=self.spec.raw,
                prepared_revision=self.revision,
                prepared_metadata=metadata,
                watch_inputs=observed,
                maintenance_error=None,
            )
            engine._set_spec(self.spec)
            return rebased, current
