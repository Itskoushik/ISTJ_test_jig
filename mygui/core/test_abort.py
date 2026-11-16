class TestAbortRequested(Exception):
    """Raised cooperatively when an operator aborts a running self test.
    Never treated as a test failure — caught separately from Exception."""
    # The name starts with ``Test``, so pytest otherwise mistakes this
    # production exception for a test class when collecting test_abort.py.
    __test__ = False

    pass
