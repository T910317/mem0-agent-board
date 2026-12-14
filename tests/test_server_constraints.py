"""離線核對伺服器的 Linux 套件鎖和容器輸入。"""
from pathlib import Path
import re


SERVER = Path(__file__).resolve().parents[1] / "server"


def read_pins(filename):
    pins = {}
    for line in (SERVER / filename).read_text(encoding="utf-8").splitlines():
        line = line.partition("#")[0].strip()
        if not line:
            continue
        match = re.fullmatch(r"([\w.-]+)(?:\[[\w,-]+\])?==([\w.+-]+)", line)
        assert match, line
        name = re.sub(r"[-_.]+", "-", match[1]).lower()
        assert name not in pins, name
        pins[name] = match[2]
    return pins


def test_container_constraints_match_direct_dependencies():
    direct = read_pins("requirements.txt")
    locked = read_pins("constraints.txt")
    assert direct.items() <= locked.items()
    assert locked["psycopg-binary"] == direct["psycopg"]
    assert "pydantic-core" in locked and "httpcore" in locked


def test_build_installs_with_constraints_and_checks_resolution():
    lines = (SERVER / "Dockerfile").read_text(encoding="utf-8").splitlines()
    copy = lines.index("COPY requirements.txt constraints.txt ./")
    install = next(i for i, s in enumerate(lines) if s.startswith("RUN pip install "))
    assert copy < install
    assert "-r requirements.txt -c constraints.txt" in lines[install]
    assert "&& pip check" in lines[install]
