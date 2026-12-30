# Mac tests

Tests for the M-series Mac port ([`mac/`](../../mac/)).

- Name files `test_mac_*.py`. pytest needs file names that aren't already used in `tests/`.
- CI runs all of `tests/` on Windows, Linux and an M-series Mac, so a test that needs a real Mac must skip elsewhere:

  ```python
  import platform, sys
  import pytest

  pytestmark = pytest.mark.skipif(
      sys.platform != "darwin" or platform.machine() != "arm64", reason="needs an M-series Mac")
  ```

Run them with `python -m pytest tests/mac/`.
