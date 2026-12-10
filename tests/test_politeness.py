import datetime as dt
import socket

import httpx
import pytest

from gao_protests.http import Blocked, RateLimited
from gao_protests.politeness import ComplianceError, Robots, check_host, no_network


def test_robots_wildcards_and_crawl_delay(fixtures):
    r = Robots((fixtures / "robots.txt").read_text())
    assert r.crawl_delay == 420
    assert r.allowed("https://www.gao.gov/products/b-424763%2Cb-424763.2")
    assert r.allowed("https://www.gao.gov/assets/900/892173.pdf")
    assert r.allowed("https://www.gao.gov/legal/bid-protests/recent")
    assert r.allowed("https://www.gao.gov/legal/bid-protests/search")  # bare page is allowed
    assert not r.allowed("https://www.gao.gov/legal/bid-protests/search?page=1")
    assert not r.allowed("https://www.gao.gov/search?f%5B0%5D=ctype_search%3ABid%20Protest%20Decision")
    assert not r.allowed("https://www.gao.gov/about/contact-us/stay-connected")
    assert r.allowed("https://www.gao.gov/core/misc/x.css")  # Allow: /core/*.css$ beats Disallow: /core/
    assert not r.allowed("https://www.gao.gov/core/misc/x.php")


def test_robots_agent_specific_group():
    r = Robots("User-agent: perplexitybot\nDisallow: /\n\nUser-agent: *\nDisallow: /x\nCrawl-delay: 10\n")
    assert r.allowed("https://www.gao.gov/products/b-1") and r.crawl_delay == 10
    r2 = Robots("User-agent: gao-protest-rag\nDisallow: /\n\nUser-agent: *\nAllow: /\n")
    assert not r2.allowed("https://www.gao.gov/products/b-1")


@pytest.mark.parametrize("url", [
    "https://epds.gao.gov/protests",
    "http://www.gao.gov/products/b-1",
    "https://gao.gov/products/b-1",
    "https://evil.example/products/b-1",
])
def test_host_allowlist_refuses(url):
    with pytest.raises(ComplianceError):
        check_host(url)


def test_pacing_honors_crawl_delay_and_persists_across_runs(make_fetcher, site, clock, repo):
    site.set("/products/b-1", "<html>ok</html>")
    f = make_fetcher()
    f.get("https://www.gao.gov/products/b-1")  # robots + page
    assert site.calls == ["/robots.txt", "/products/b-1"]
    assert len(clock.sleeps) == 1 and clock.sleeps[0] >= 420 + 5
    # A brand-new Fetcher (new CLI run) still waits: last_request_at lives in the DB.
    f2 = make_fetcher()
    f2.get("https://www.gao.gov/products/b-1")  # robots served from the 24h cache file
    assert site.calls[-1] == "/products/b-1" and site.calls.count("/robots.txt") == 1
    assert len(clock.sleeps) == 2 and clock.sleeps[1] >= 420
    assert repo.checkpoint()["last_request_at"] == clock.t


def test_robots_disallowed_url_is_never_requested(make_fetcher, site):
    f = make_fetcher()
    with pytest.raises(ComplianceError):
        f.get("https://www.gao.gov/legal/bid-protests/search?page=3")
    assert "/legal/bid-protests/search?page=3" not in site.calls


def test_403_stops_immediately(make_fetcher, site):
    site.set("/products/b-1", "Access Denied", status=403)
    f = make_fetcher()
    with pytest.raises(Blocked) as e:
        f.get("https://www.gao.gov/products/b-1")
    assert e.value.exit_code == 3
    assert site.calls.count("/products/b-1") == 1  # no retry


def test_429_backoff_then_clean_exit(make_fetcher, site, clock):
    site.set("/products/b-1", "slow down", status=429, headers={"Retry-After": "120"})
    f = make_fetcher()
    with pytest.raises(RateLimited):
        f.get("https://www.gao.gov/products/b-1")
    assert site.calls.count("/products/b-1") == 3  # 1 + max_429_retries(2)
    assert clock.sleeps.count(120.0) == 2


def test_offsite_redirect_refused(make_fetcher, site):
    site.set("/products/b-1", "", status=302, headers={"Location": "https://epds.gao.gov/x"})
    f = make_fetcher()
    with pytest.raises(ComplianceError):
        f.get("https://www.gao.gov/products/b-1")


def test_no_network_guard():
    with no_network():
        with pytest.raises(ComplianceError):
            socket.create_connection(("www.gao.gov", 443))
        with pytest.raises(ComplianceError):
            httpx.get("https://www.gao.gov/")
    assert socket.create_connection is not None
