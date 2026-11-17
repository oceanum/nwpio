"""Shared fixtures."""

import pytest

from nwpio.rangefetch import RangeFetcher
from tests.fakes import Cycle


@pytest.fixture
def gfs():
    return Cycle("gfs")


@pytest.fixture
def ecmwf():
    return Cycle("ecmwf-hres", max_lead_time=6)


@pytest.fixture
def make_fetcher():
    """Build a RangeFetcher on a Cycle's fake session, recording its sleeps."""

    def make(cycle, mirrors=None, **kwargs):
        fetcher = RangeFetcher(
            cycle.provider,
            cycle.provider.get_mirrors(mirrors),
            session=cycle.session,
            sleep=lambda seconds: fetcher.sleeps.append(seconds),
            **kwargs,
        )
        fetcher.sleeps = []
        return fetcher

    return make
