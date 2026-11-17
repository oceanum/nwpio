"""Synthetic GRIB files, their indexes and a fake HTTP layer for range fetch tests."""

import json
import re
from datetime import datetime

import eccodes
import numpy as np
import requests

from nwpio.providers import get_provider
from nwpio.sources import create_data_source

CYCLE = datetime(2026, 11, 17, 6)

# shortName, averaged, GFS var, GFS level, ECMWF param, ECMWF levtype
FIELDS = [
    ("10u", False, "UGRD", "10 m above ground", "10u", "sfc"),
    ("10v", False, "VGRD", "10 m above ground", "10v", "sfc"),
    ("prate", False, "PRATE", "surface", "tprate", "sfc"),
    ("prate", True, "PRATE", "surface", "mtpr", "sfc"),
    ("2t", False, "TMP", "2 m above ground", "2t", "sfc"),
]


def make_message(short_name, lead_time, averaged=False, seed=0):
    """A complete GRIB2 message on a 4 x 3 grid."""
    gid = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    keys = {
        "Ni": 4,
        "Nj": 3,
        "latitudeOfFirstGridPointInDegrees": 1.0,
        "latitudeOfLastGridPointInDegrees": -1.0,
        "longitudeOfFirstGridPointInDegrees": 0.0,
        "longitudeOfLastGridPointInDegrees": 3.0,
        "iDirectionIncrementInDegrees": 1.0,
        "jDirectionIncrementInDegrees": 1.0,
        "dataDate": int(CYCLE.strftime("%Y%m%d")),
        "dataTime": CYCLE.hour * 100,
    }
    if averaged:
        keys["productDefinitionTemplateNumber"] = 8
    keys["shortName"] = short_name
    if averaged:
        keys["typeOfStatisticalProcessing"] = 0
        keys["stepRange"] = f"{lead_time - 1}-{lead_time}"
    else:
        keys["step"] = lead_time
    for key, value in keys.items():
        eccodes.codes_set(gid, key, value)
    eccodes.codes_set_values(gid, np.arange(12.0) + seed + 100 * lead_time)
    message = eccodes.codes_get_message(gid)
    eccodes.codes_release(gid)
    return message


def make_file(lead_time, order=None):
    """Messages of one synthetic file with their GFS idx and ECMWF index text.

    The analysis file has no averaged field, as in GFS. ``order`` reorders the
    messages, to build a mirror whose file is laid out differently.
    """
    fields = [f for f in FIELDS if lead_time > 0 or not f[1]]
    if order:
        fields = [fields[i] for i in order]
    messages, idx, index, offset = [], [], [], 0
    for number, spec in enumerate(fields, 1):
        short, averaged, var, level, param, levtype = spec
        # Seeded by field, so a message is the same wherever it sits in a file
        message = make_message(short, lead_time, averaged, seed=FIELDS.index(spec))
        if lead_time == 0:
            forecast = "anl"
        elif averaged:
            forecast = f"{lead_time - 1}-{lead_time} hour ave fcst"
        else:
            forecast = f"{lead_time} hour fcst"
        idx.append(f"{number}:{offset}:d={CYCLE:%Y%m%d%H}:{var}:{level}:{forecast}:")
        index.append(
            json.dumps(
                {
                    "domain": "g",
                    "date": f"{CYCLE:%Y%m%d}",
                    "time": f"{CYCLE:%H}00",
                    "type": "fc",
                    "stream": "oper",
                    "step": str(lead_time),
                    "levtype": levtype,
                    "param": param,
                    "_offset": offset,
                    "_length": len(message),
                }
            )
        )
        messages.append(message)
        offset += len(message)
    return messages, "\n".join(idx) + "\n", "\n".join(index) + "\n"


class FakeResponse:
    def __init__(self, status_code, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    def iter_content(self, chunk_size=1):
        yield self.content

    def close(self):
        pass


class FakeSession:
    """Serves in-memory objects by URL, honouring Range, with injectable faults.

    A fault is a function taking the healthy FakeResponse and returning the one
    to serve, or raising. ``fail(pattern, fault, times)`` applies it to the next
    ``times`` requests whose URL matches the regular expression ``pattern``.
    """

    def __init__(self):
        self.objects = {}
        self.etags = {}
        self.faults = []
        self.requests = []

    def fail(self, pattern, fault, times=1, ranged=None):
        self.faults.append([re.compile(pattern), fault, times, ranged])

    def count(self, pattern):
        return sum(bool(re.search(pattern, url)) for url, _ in self.requests)

    def get(self, url, headers=None, stream=False, timeout=None):
        headers = headers or {}
        self.requests.append((url, headers.get("Range")))
        if url not in self.objects:
            return FakeResponse(404)
        body = self.objects[url]
        out = {"ETag": self.etags.get(url, "etag")}
        value = headers.get("Range")
        if value:
            start, last = re.match(r"bytes=(\d+)-(\d*)$", value).groups()
            start = int(start)
            last = min(int(last), len(body) - 1) if last else len(body) - 1
            data = body[start : last + 1]
            out["Content-Range"] = f"bytes {start}-{last}/{len(body)}"
            response = FakeResponse(206, data, out)
        else:
            response = FakeResponse(200, body, out)
        out["Content-Length"] = str(len(response.content))
        for fault in self.faults:
            pattern, func, times, ranged = fault
            if times and pattern.search(url) and ranged in (None, bool(value)):
                fault[2] -= 1
                return func(response)
        return response


# Faults


def connection_error(response):
    raise requests.ConnectionError("connection reset")


def status(code):
    return lambda response: FakeResponse(code)


def short_read(response):
    """Body cut short while the headers still promise all of it."""
    return FakeResponse(response.status_code, response.content[:-7], response.headers)


def ignore_range(response):
    """A server that ignores Range and answers 200 with some whole file."""
    return FakeResponse(200, b"GRIB" + bytes(996), {"Content-Length": "1000"})


def corrupt(position, replacement):
    """Overwrite bytes of the body, keeping its length."""

    def fault(response):
        data = bytearray(response.content)
        where = position if position >= 0 else len(data) + position
        data[where : where + len(replacement)] = replacement
        return FakeResponse(response.status_code, bytes(data), response.headers)

    return fault


def shifted_range(response):
    """Right number of bytes, but Content-Range names a different range."""
    headers = dict(response.headers)
    start, last, total = re.match(
        r"bytes (\d+)-(\d+)/(\d+)", headers["Content-Range"]
    ).groups()
    headers["Content-Range"] = f"bytes {int(start) + 1}-{int(last) + 1}/{total}"
    return FakeResponse(206, response.content, headers)


class Cycle:
    """A synthetic cycle of one product published on fake mirrors."""

    def __init__(self, product="gfs", max_lead_time=3, mirrors=None):
        self.product = product
        self.provider = get_provider(product)
        self.session = FakeSession()
        source = create_data_source(
            product=product,
            resolution="0p25",
            cycle=CYCLE,
            max_lead_time=max_lead_time,
            source_bucket="unused",
            destination_bucket=None,
        )
        self.keys = source.get_source_keys()
        self.paths = [path for _, path in self.keys]
        self.messages = {}
        for lead_time, path in self.keys:
            self.messages[path] = make_file(lead_time)[0]
            for mirror in self.provider.mirrors:
                if mirrors is None or mirror.name in mirrors:
                    self.publish(mirror.name, lead_time)

    def mirror(self, name):
        return self.provider.get_mirrors([name])[0]

    def url(self, name, path, index=False):
        path = self.provider.index_path(path) if index else path
        return self.mirror(name).url(path)

    def publish(self, name, lead_time, order=None):
        path = dict(self.keys)[lead_time]
        messages, idx, index = make_file(lead_time, order)
        text = idx if self.product == "gfs" else index
        self.session.objects[self.url(name, path)] = b"".join(messages)
        self.session.objects[self.url(name, path, index=True)] = text.encode()

    def remove(self, name, path, index=False):
        del self.session.objects[self.url(name, path, index)]
