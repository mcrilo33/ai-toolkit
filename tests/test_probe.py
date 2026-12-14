# TEMPORARY (#596): unit costs on the CI runner, printed as a warning; removed by a later commit of this branch
import resource
import statistics
import subprocess
import time
import warnings
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "scripts/lib.sh"


def wall(argv):
    t = time.perf_counter()
    subprocess.run(argv, capture_output=True)
    return (time.perf_counter() - t) * 1000


def cpu(code, n=50):
    a = resource.getrusage(resource.RUSAGE_CHILDREN)
    subprocess.run(["bash", "-c", f"for i in {{1..{n}}}; do {code}; done"], capture_output=True, cwd=LIB.parent)
    b = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (b.ru_utime + b.ru_stime - a.ru_utime - a.ru_stime) * 1000 / n


def test_probe(tmp_path):
    first, second, link, plain = [], [], [], []
    for i in range(25):
        f, ln, g = tmp_path / f"s{i}", tmp_path / f"l{i}", tmp_path / f"g{i}"
        for p in (f, g):
            p.write_text(f"#!/bin/bash\n# {p} {time.time()}\nexit 0\n")
        f.chmod(0o755)
        first.append(wall([str(f)]))
        second.append(wall([str(f)]))
        ln.symlink_to(tmp_path / "s0")
        link.append(wall([str(ln)]))
        plain.append(wall(["/bin/bash", str(g)]))
    out = [f"{k}={statistics.median(v):.1f}ms" for k, v in (("fresh-first", first), ("fresh-second", second), ("symlink", link), ("bash-file", plain))]
    for k, c in {"subshell": "x=$(:)", "dirname": "dirname /a/b", "tr": "tr a b < /dev/null", "sed": "sed s/a/b/ < /dev/null", "jq": "jq -n 1", "git": "git rev-parse HEAD", "date": "date +%s",
                 "bash": "bash -c :", "lib": "bash -c '. ./lib.sh'"}.items():
        out.append(f"{k}={cpu(c):.2f}ms-cpu")
    out.append("bash " + subprocess.run(["bash", "-c", "type -p bash jq git; echo $BASH_VERSION"], capture_output=True, text=True).stdout.replace("\n", " "))
    warnings.warn("PROBE " + " ".join(out), stacklevel=1)
