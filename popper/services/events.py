"""Events responsibility service."""
from __future__ import annotations
from .base import HostService

class EventsService(HostService):

    def subscribe(self):
        queue = self.dependencies.queue
        q: queue.Queue = queue.Queue(maxsize=16)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q):
        self._subscribers.discard(q)

    def _broadcast(self, patch):
        canonical = self.dependencies.canonical
        queue = self.dependencies.queue
        json = self.dependencies.json
        frame = ("data: " + canonical(patch) + "\n\n").encode("utf-8")
        for subscriber in tuple(self._subscribers):
            try:
                subscriber.put_nowait(frame)
            except queue.Full:
                merged = {}
                while True:
                    try:
                        pending = subscriber.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        value = json.loads(pending.decode("utf-8")[6:])
                        if value.get("context") == patch.get("context"):
                            merged.update(value)
                    except (ValueError, UnicodeError):
                        continue
                merged.update(patch)
                subscriber.put_nowait(("data: " + canonical(merged) + "\n\n").encode("utf-8"))

    def _research_run_sig(self, run_dir):
        from pathlib import Path
        import json as _json
        from ..core import canonical as _canonical, portable_path

        run_path = Path(run_dir)
        manifest_path = run_path / 'research.json'
        diag_sig = self._path_sig(run_path / 'diagnostics')
        rev_sig = self._path_sig(run_path / 'revisions')
        worktree_sig = self._path_sig(run_path / 'revision-worktrees.sqlite')
        split_sig = self._path_sig(run_path / 'split-confirmation.json')
        input_sigs = ()
        source_sig = None
        if manifest_path.is_file():
            try:
                manifest = _json.loads(manifest_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                manifest = None
            if isinstance(manifest, dict):
                proj_raw = manifest.get('project')
                proj_path = Path(proj_raw) if isinstance(proj_raw, str) and proj_raw else None
                identity = manifest.get('input_identity')
                input_hashes = identity.get('input_hashes') if isinstance(identity, dict) else None
                proj_resolved = None
                if proj_path is not None:
                    try:
                        if proj_path.is_dir():
                            proj_resolved = proj_path.resolve()
                    except OSError:
                        proj_resolved = None
                if proj_resolved is not None and isinstance(input_hashes, dict):
                    items = []
                    for rel in sorted(input_hashes):
                        norm = portable_path(rel) if isinstance(rel, str) else None
                        if norm is None:
                            items.append((rel, None))
                            continue
                        target = proj_resolved / norm
                        try:
                            resolved_target = target.resolve()
                            sig = (
                                self._path_sig(resolved_target)
                                if resolved_target.is_relative_to(proj_resolved)
                                else None
                            )
                        except OSError:
                            sig = None
                        items.append((rel, sig))
                    input_sigs = tuple(items)
                if proj_resolved is not None:
                    git_dir = proj_resolved / '.git'
                    has_git_rev = False
                    rev_root = run_path / 'revisions'
                    if not git_dir.exists() and rev_root.is_dir():
                        try:
                            for rev_manifest_path in rev_root.glob('REV-*/revision.json'):
                                rev_doc = _json.loads(rev_manifest_path.read_text(encoding='utf-8'))
                                sc = ((rev_doc.get('identity') or {}).get('source_control') or {})
                                if sc.get('kind') == 'git':
                                    has_git_rev = True
                                    break
                        except (OSError, ValueError, AttributeError):
                            has_git_rev = False
                    git_sig = None
                    if git_dir.exists():
                        git_sig = (
                            self._path_sig(git_dir / 'HEAD'),
                            self._path_sig(git_dir / 'index'),
                            self._path_sig(git_dir / 'refs'),
                        )
                    sc_sig = None
                    if git_dir.exists() or worktree_sig is not None or has_git_rev:
                        try:
                            from ..research.revisions import source_control_provenance
                            exp_spec = _json.loads((proj_resolved / 'experiment.json').read_text(encoding='utf-8'))
                            code_files = exp_spec.get('code_files') or ()
                            sc_sig = _canonical(source_control_provenance(proj_resolved, code_files))
                        except Exception:
                            sc_sig = None
                    if git_sig is not None or sc_sig is not None:
                        source_sig = (git_sig, sc_sig)
        return (
            str(run_dir),
            self._path_sig(manifest_path),
            self._path_sig(run_path / 'research.sqlite'),
            diag_sig,
            rev_sig,
            worktree_sig,
            split_sig,
            input_sigs,
            source_sig,
        )

    def _fingerprints(self):
        SESSIONS_REL = self.dependencies.SESSIONS_REL
        STATE_DIR = self.dependencies.STATE_DIR
        if self.mode == 'experiment':
            state_src = self.project / '.popper' / 'state.db'
        else:
            state_src = self.project / STATE_DIR
        return {
            'state': (self._path_sig(state_src), self._job_sig(self.job)),
            'workspace': (self._path_sig(self.workspaces.registry_path), self._path_sig(self.workspaces.current().path)),
            'campaign': (self._path_sig(self.campaign_dir / 'campaign.json') if self.campaign_dir else None, self._job_sig(self.campaign_job), self._vendor_sig()),
            'research': tuple(self._research_run_sig(run_dir) for run_dir in self.research_runs),
            'chat': (str(self.workspace.root), self._path_sig(self.workspace.root / SESSIONS_REL), self._path_sig(self.workspace.root / (str(SESSIONS_REL) + '-wal'))),
        }

    def _start_monitor(self):
        threading = self.dependencies.threading
        baseline = self._fingerprints()
        builders = {"state": "state_payload", "workspace": "workspace_payload",
                    "campaign": "campaign_payload", "research": "research_payload", "chat": "chat_payload"}

        def loop():
            consumed = dict(baseline)
            while not self._monitor_stop.wait(1.0):
                try:
                    context = {"workspace_id": self.workspaces.current_wid(),
                               "navigation_version": self.navigation_version}
                    current = self._fingerprints()
                    changed = {name for name in current if current[name] != consumed.get(name)}
                    patch, successful = {}, {}
                    for name in changed:
                        acquired = name != "chat" or self.chat_lock.acquire(blocking=False)
                        if not acquired:
                            continue
                        try:
                            patch[name] = getattr(self, builders[name])()
                            successful[name] = current[name]
                        except Exception as error:
                            errors = getattr(self, "monitor_errors", {})
                            errors[name] = {"error_type": type(error).__name__, "retry_pending": True}
                            self.monitor_errors = errors
                        finally:
                            if name == "chat":
                                self.chat_lock.release()
                    latest = {"workspace_id": self.workspaces.current_wid(),
                              "navigation_version": self.navigation_version}
                    if context != latest:
                        consumed = {}
                        continue
                    if patch:
                        patch["context"] = context
                        self._broadcast(patch)
                        consumed.update(successful)
                        errors = getattr(self, "monitor_errors", {})
                        for name in successful:
                            errors.pop(name, None)
                        self.monitor_errors = errors
                except Exception:
                    # No fingerprint is consumed until a complete patch has been delivered.
                    continue
        self._monitor_thread = threading.Thread(target=loop, daemon=True)
        self._monitor_thread.start()
