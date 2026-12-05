"""Exact-release offline suite entry point. No standalone production probes."""
import sys


def network_guard(event, args):
    if event in ("subprocess.Popen", "os.system"):
        raise RuntimeError("External process creation is disabled during release tests")
    if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        raise RuntimeError("External name lookup is disabled during release tests")
    if event in ("socket.connect", "socket.sendto") and isinstance(args[-1], tuple):
        raise RuntimeError("Network access is disabled during release tests")


if __name__ == "__main__":
    sys.addaudithook(network_guard)
    import pytest

    # Normal collection includes a standalone production probe that runs at import.
    sys.path.insert(0, ".")
    raise SystemExit(pytest.main([
        "-q", "--tb=short", "-p", "no:cacheprovider", "scripts", "--ignore=scripts/test_candidate.py",
    ]))
