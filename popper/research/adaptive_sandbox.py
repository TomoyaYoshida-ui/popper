"""Minimal Linux mount whitelist for generated regression code."""
import importlib.util
import math
import os
from pathlib import Path
import subprocess
import sys
import sysconfig
import time
import uuid
from ..core import ProtocolError

BOOTSTRAP = '''import os,resource,runpy,sys
resource.setrlimit(resource.RLIMIT_AS,(4*1024**3,4*1024**3))
resource.setrlimit(resource.RLIMIT_CPU,(300,300))
resource.setrlimit(resource.RLIMIT_FSIZE,(64*1024**2,64*1024**2))
available=sorted(os.sched_getaffinity(0));os.sched_setaffinity(0,available[:2])
sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name='__main__')
'''


def strict_executor(command, workspace, env, stdout, stderr, spec, *, cancel_event=None):
    if sys.platform != 'linux' or os.getuid() == 0 or not spec.sandboxed:
        raise ProtocolError('Adaptive generated code requires non-root Linux sandbox execution')
    cgroup_root=Path('/sys/fs/cgroup/popper-adaptive')
    if not cgroup_root.is_dir():
        raise ProtocolError('Delegated adaptive cgroup is required for aggregate memory/PID limits')
    cgroup=cgroup_root/('job-'+uuid.uuid4().hex)
    cgroup.mkdir()
    for name,value in [('memory.max',str(4*1024**3)),('memory.swap.max','0'),
                       ('pids.max',str(spec.max_processes)),('cpu.max','200000 100000')]:
        (cgroup/name).write_text(value)
    argv = ['bwrap', '--unshare-all', '--die-with-parent', '--new-session', '--proc', '/proc',
            '--dev', '/dev', '--tmpfs', '/tmp']
    roots = ['/usr', '/lib', '/lib64', str(Path(sys.prefix).resolve())]
    mounted = []
    for root in roots:
        if Path(root).exists() and root not in mounted:
            argv.extend(['--ro-bind', root, root])
            mounted.append(root)
    if Path('/etc/ld.so.cache').exists():
        argv.extend(['--ro-bind', '/etc/ld.so.cache', '/etc/ld.so.cache'])
    # A wheel installation places the evaluator and sealed generator code inside
    # the otherwise permitted dependency runtime. Keep that host package hidden.
    internal_roots={Path(__file__).resolve().parents[1]}
    internal_roots.update(Path(sysconfig.get_path(role))/'popper' for role in ('purelib','platlib'))
    for internal in sorted(internal_roots):
        if internal.is_dir() and any(internal.is_relative_to(Path(root)) for root in mounted):
            argv.extend(['--tmpfs',str(internal)])
    # Dependency installation is unavailable inside the candidate namespace.
    for module in ('pip', 'ensurepip'):
        found = importlib.util.find_spec(module)
        if found and found.submodule_search_locations:
            for location in found.submodule_search_locations:
                argv.extend(['--tmpfs', location])
    for root in (Path(sys.prefix)/'bin', Path('/usr/bin')):
        for name in ('pip','pip3','pip3.12'):
            if (root/name).exists():argv.extend(['--ro-bind','/dev/null',str(root/name)])
    for name in ('code', 'inputs'):
        argv.extend(['--ro-bind', str(workspace / name), '/workspace/' + name])
    argv.extend(['--dir','/workspace/outputs','--tmpfs','/workspace/tmp'])
    for name in spec.outputs:
        destination=workspace/name
        destination.parent.mkdir(parents=True,exist_ok=True)
        destination.touch(exist_ok=True)
        argv.extend(['--bind',str(destination),'/workspace/'+name])
    translated = [str(v).replace(str(workspace), '/workspace') for v in command[1:]]
    argv.extend(['--chdir', '/workspace', '--', command[0], '-c', BOOTSTRAP, *translated])
    env = {k: v for k, v in env.items() if k not in {'PYTHONPATH', 'PYTHONHOME'}}
    env = {k:str(v).replace(str(workspace),'/workspace') for k,v in env.items()}
    env.update(OMP_NUM_THREADS='2', OPENBLAS_NUM_THREADS='2', MKL_NUM_THREADS='2',
               HOME='/workspace/tmp', TMPDIR='/workspace/tmp')
    # Move the launcher into its resource group before it can start candidate code.
    launcher='import os,sys\nf=open(sys.argv[1],"w");f.write(str(os.getpid())+"\\n");f.close()\nassert os.path.basename(os.path.dirname(sys.argv[1])) in open("/proc/self/cgroup").read()\nos.execvp(sys.argv[2],sys.argv[2:])'
    proc = subprocess.Popen([sys.executable,'-c',launcher,str(cgroup/'cgroup.procs'),*argv], env=env, stdout=stdout, stderr=stderr,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline=time.monotonic()+spec.timeout_seconds
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                raise ProtocolError('Adaptive execution cancelled')
            if time.monotonic()>deadline:
                raise subprocess.TimeoutExpired(argv,spec.timeout_seconds)
            time.sleep(.05)
        if proc.returncode != 0:
            raise ProtocolError('Sandboxed candidate failed; see the retained worker stderr')
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise
    finally:
        (cgroup/'cgroup.kill').write_text('1')
        cgroup.rmdir()


strict_executor.execution_backend = 'linux_bubblewrap_whitelist_v1'

MAX_MEM_LIMIT_MB = 4096

BOOTSTRAP_V2 = '''import os,resource,runpy,sys
_mem=int(os.environ.pop("POPPER_MEM_LIMIT_BYTES"))
_cpu=int(os.environ.pop("POPPER_CPU_TIME_SECONDS"))
resource.setrlimit(resource.RLIMIT_AS,(_mem,_mem))
resource.setrlimit(resource.RLIMIT_CPU,(_cpu,_cpu))
resource.setrlimit(resource.RLIMIT_FSIZE,(64*1024**2,64*1024**2))
available=sorted(os.sched_getaffinity(0))
if available:
    os.sched_setaffinity(0,available[:2])
sys.argv=sys.argv[1:];runpy.run_path(sys.argv[0],run_name='__main__')
'''


def _resolve_resource_limits(spec):
    mem_limit_mb = getattr(spec, 'mem_limit_mb', None)
    if mem_limit_mb is None:
        mem_mb = MAX_MEM_LIMIT_MB
    else:
        mem_mb = min(int(mem_limit_mb), MAX_MEM_LIMIT_MB)
    mem_bytes = mem_mb * 1024 * 1024
    cpu_time = getattr(spec, 'cpu_time_seconds', None)
    if cpu_time is not None:
        cpu_seconds = max(1, int(cpu_time))
    else:
        cpu_seconds = max(1, int(math.ceil(spec.timeout_seconds)))
    return mem_bytes, cpu_seconds


def _translate_workspace_arg(value, workspace):
    text = str(value)
    ws_str = str(workspace)
    ws_res = str(Path(workspace).resolve())
    for prefix in sorted({ws_str, ws_res}, key=len, reverse=True):
        if text == prefix:
            return '/workspace'
        if text.startswith(prefix + os.sep) or text.startswith(prefix + '/'):
            suffix = text[len(prefix):].replace('\\', '/')
            return '/workspace' + suffix
    return text


def build_strict_v2_invocation(command, workspace, env, spec, *,
                               mounted_roots=None, internal_roots=None,
                               create_outputs=True):
    workspace = Path(workspace).resolve()
    argv = ['bwrap', '--unshare-all', '--die-with-parent', '--new-session',
            '--proc', '/proc', '--dev', '/dev', '--tmpfs', '/tmp']
    roots = (list(mounted_roots) if mounted_roots is not None
             else ['/usr', '/lib', '/lib64', str(Path(sys.prefix).resolve())])
    mounted = []
    for root in roots:
        if Path(root).exists() and root not in mounted:
            argv.extend(['--ro-bind', root, root])
            mounted.append(root)
    if Path('/etc/ld.so.cache').exists():
        argv.extend(['--ro-bind', '/etc/ld.so.cache', '/etc/ld.so.cache'])
    mounted_resolved = [Path(r).resolve() for r in mounted]
    hidden_dirs = []
    if internal_roots is None:
        internal_set = {Path(__file__).resolve().parents[1]}
        internal_set.update(Path(sysconfig.get_path(role)) / 'popper'
                            for role in ('purelib', 'platlib'))
    else:
        internal_set = {Path(p) for p in internal_roots}
    for internal in sorted(internal_set):
        resolved_internal = internal.resolve()
        if internal.is_dir() and any(resolved_internal.is_relative_to(r) for r in mounted_resolved):
            argv.extend(['--tmpfs', str(internal)])
            hidden_dirs.append(resolved_internal)
    for module in ('pip', 'ensurepip'):
        found = importlib.util.find_spec(module)
        if found and found.submodule_search_locations:
            for location in found.submodule_search_locations:
                loc_path = Path(location).resolve()
                if any(loc_path.is_relative_to(r) for r in mounted_resolved):
                    argv.extend(['--tmpfs', str(location)])
                    hidden_dirs.append(loc_path)
    for root in (Path(sys.prefix) / 'bin', Path('/usr/bin')):
        for name in ('pip', 'pip3', 'pip3.12'):
            candidate = root / name
            if candidate.exists() and any(candidate.resolve().is_relative_to(r) for r in mounted_resolved):
                argv.extend(['--ro-bind', '/dev/null', str(candidate)])
    code_root = (workspace / 'code').resolve()
    argv.extend(['--ro-bind', str(code_root), '/workspace/code'])
    inputs_dir = (workspace / 'inputs').resolve()
    if inputs_dir.is_dir():
        argv.extend(['--ro-bind', str(inputs_dir), '/workspace/inputs'])
    else:
        argv.extend(['--dir', '/workspace/inputs'])
    probe_host = (workspace / '_popper_execution_probe.py').resolve()
    if getattr(spec, 'require_edit_coverage', False):
        argv.extend(['--ro-bind', str(probe_host), '/workspace/_popper_execution_probe.py'])
    argv.extend(['--dir', '/workspace/outputs', '--tmpfs', '/workspace/tmp'])
    output_binds = list(spec.outputs)
    if (getattr(spec, 'require_edit_coverage', False)
            and 'outputs/_popper_execution.json' not in output_binds):
        output_binds.append('outputs/_popper_execution.json')
    output_map = {}
    for name in output_binds:
        destination = (workspace / name).resolve()
        if create_outputs:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.touch(exist_ok=True)
        ns_output = '/workspace/' + name
        argv.extend(['--bind', str(destination), ns_output])
        output_map[destination] = ns_output
    seen_sealed = set()
    for raw_path in getattr(spec, 'sealed_reads', ()):
        resolved = Path(raw_path).resolve()
        if not resolved.exists():
            continue
        ns_target = None
        if resolved.is_relative_to(code_root) and resolved != code_root:
            ns_target = '/workspace/code/' + resolved.relative_to(code_root).as_posix()
        elif inputs_dir.is_dir() and resolved.is_relative_to(inputs_dir) and resolved != inputs_dir:
            ns_target = '/workspace/inputs/' + resolved.relative_to(inputs_dir).as_posix()
        elif resolved in output_map:
            ns_target = output_map[resolved]
        elif getattr(spec, 'require_edit_coverage', False) and resolved == probe_host:
            ns_target = '/workspace/_popper_execution_probe.py'
        else:
            for root_path in mounted_resolved:
                if resolved.is_relative_to(root_path):
                    if not any(resolved.is_relative_to(hidden) for hidden in hidden_dirs):
                        ns_target = str(resolved)
                    break
        if ns_target and ns_target not in seen_sealed:
            seen_sealed.add(ns_target)
            if resolved.is_dir():
                argv.extend(['--tmpfs', ns_target])
            else:
                argv.extend(['--ro-bind', '/dev/null', ns_target])
    translated = [_translate_workspace_arg(v, workspace) for v in command[1:]]
    argv.extend(['--chdir', '/workspace', '--', command[0], '-c', BOOTSTRAP_V2, *translated])
    mem_bytes, cpu_seconds = _resolve_resource_limits(spec)
    clean_env = {k: v for k, v in env.items() if k not in {'PYTHONPATH', 'PYTHONHOME'}}
    clean_env = {k: _translate_workspace_arg(v, workspace) for k, v in clean_env.items()}
    clean_env.update(
        OMP_NUM_THREADS='2',
        OPENBLAS_NUM_THREADS='2',
        MKL_NUM_THREADS='2',
        HOME='/workspace/tmp',
        TMPDIR='/workspace/tmp',
        POPPER_MEM_LIMIT_BYTES=str(mem_bytes),
        POPPER_CPU_TIME_SECONDS=str(cpu_seconds),
    )
    return argv, clean_env, mem_bytes, cpu_seconds


def strict_executor_v2(command, workspace, env, stdout, stderr, spec, *, cancel_event=None):
    if sys.platform != 'linux' or os.getuid() == 0 or not spec.sandboxed:
        raise ProtocolError('Adaptive generated code requires non-root Linux sandbox execution')
    cgroup_root = Path('/sys/fs/cgroup/popper-adaptive')
    if not cgroup_root.is_dir():
        raise ProtocolError('Delegated adaptive cgroup is required for aggregate memory/PID limits')
    argv, clean_env, mem_bytes, _cpu_seconds = build_strict_v2_invocation(
        command, workspace, env, spec)
    cgroup = cgroup_root / ('job-' + uuid.uuid4().hex)
    cgroup.mkdir()
    for name, value in [('memory.max', str(mem_bytes)), ('memory.swap.max', '0'),
                        ('pids.max', str(spec.max_processes)), ('cpu.max', '200000 100000')]:
        (cgroup / name).write_text(value)
    launcher = ('import os,sys\n'
                'f=open(sys.argv[1],"w");f.write(str(os.getpid())+"\\n");f.close()\n'
                'assert os.path.basename(os.path.dirname(sys.argv[1])) in open("/proc/self/cgroup").read()\n'
                'os.execvp(sys.argv[2],sys.argv[2:])')
    proc = subprocess.Popen(
        [sys.executable, '-c', launcher, str(cgroup / 'cgroup.procs'), *argv],
        env=clean_env, stdout=stdout, stderr=stderr,
        stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.monotonic() + spec.timeout_seconds
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                raise ProtocolError('Adaptive execution cancelled')
            if time.monotonic() > deadline:
                raise subprocess.TimeoutExpired(argv, spec.timeout_seconds)
            time.sleep(.05)
        if proc.returncode != 0:
            raise ProtocolError('Sandboxed candidate failed; see the retained worker stderr')
    except BaseException:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        raise
    finally:
        (cgroup / 'cgroup.kill').write_text('1')
        cgroup.rmdir()


strict_executor_v2.execution_backend = 'linux_bubblewrap_whitelist_v2'
