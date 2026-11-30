"""Read-only HTTP surface, inert rendering, bounded errors, and privacy checks."""

import json
import logging
import re
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import pytest
from flask import render_template

from app import SafeGunicornLogger, create_app
from app.content import STATIC_ROOT, prepare_story, validate_story


def assert_security_headers(response):
    policy = dict(
        directive.strip().split(" ", 1)
        for directive in response.headers["Content-Security-Policy"].split(";")
    )
    assert policy == {
        "default-src": "'none'",
        "script-src": "'self'",
        "script-src-attr": "'none'",
        "style-src": "'self'",
        "style-src-attr": "'none'",
        "img-src": "'self'",
        "font-src": "'self'",
        "connect-src": "'none'",
        "object-src": "'none'",
        "base-uri": "'none'",
        "frame-ancestors": "'none'",
        "form-action": "'none'",
        "frame-src": "'none'",
        "worker-src": "'none'",
        "media-src": "'none'",
    }
    for header, value in {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        "Cross-Origin-Resource-Policy": "same-origin",
    }.items():
        assert response.headers[header] == value
    assert "Set-Cookie" not in response.headers
    assert not any(name.lower().startswith("access-control-") for name in response.headers.keys())


@pytest.mark.parametrize(
    ("path", "mimetype", "cache"),
    [
        ("/", "text/html", "no-cache"),
        ("/healthz", "application/json", "no-store"),
        ("/static/story.css", "text/css", "public, max-age=3600"),
        ("/static/art/goa.svg", "image/svg+xml", "public, max-age=3600"),
    ],
)
def test_get_and_head_contract(client, path, mimetype, cache):
    response = client.get(path)
    head = client.head(path)
    assert response.status_code == head.status_code == 200
    assert response.mimetype == head.mimetype == mimetype
    assert response.headers["Cache-Control"] == head.headers["Cache-Control"] == cache
    assert response.data
    assert head.data == b""
    assert head.content_length == response.content_length
    assert_security_headers(response)
    assert_security_headers(head)
    assert "Strict-Transport-Security" not in response.headers


def test_health_is_minimal_and_assets_have_conditional_caching(client, app):
    assert client.get("/healthz").data == b'{"status":"ok"}\n'
    for name in app.extensions["portfolio"]["assets"]:
        path = f"/static/{name}"
        response = client.get(path)
        assert response.status_code == 200
        assert "immutable" not in response.headers["Cache-Control"]
        assert response.headers["Last-Modified"]
        cached = client.get(path, headers={"If-None-Match": response.headers["ETag"]})
        assert cached.status_code == 304
        assert cached.data == b""
        assert_security_headers(cached)
    assert client.get("/static/story.js").mimetype in {"text/javascript", "application/javascript"}
    assert client.get("/static/fonts/pixelify-sans.ttf").mimetype == "font/ttf"


def test_rendered_static_urls_use_content_versions(client, app, parse_html):
    versions = app.extensions["portfolio"]["asset_versions"]
    assert versions == {
        name: sha256((STATIC_ROOT / name).read_bytes()).hexdigest()[:12]
        for name in app.extensions["portfolio"]["assets"]
    }
    for path in ("/", "/missing"):
        document = parse_html(client.get(path).get_data(as_text=True))
        rendered_assets = []
        for _, attrs in document.elements:
            for attribute in ("href", "src"):
                value = attrs.get(attribute, "")
                if value.startswith("/static/"):
                    rendered_assets.append(value)
        assert rendered_assets
        for value in rendered_assets:
            parsed = urlsplit(value)
            name = parsed.path.removeprefix("/static/")
            assert parse_qs(parsed.query) == {"v": [versions[name]]}


@pytest.mark.parametrize(
    "method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"]
)
def test_only_get_and_head_are_allowed(client, method):
    for path in ("/", "/healthz", "/static/story.js"):
        response = client.open(path, method=method)
        assert response.status_code == 405
        assert {part.strip() for part in response.headers["Allow"].split(",")} == {"GET", "HEAD"}
        assert response.headers["Cache-Control"] == "no-store"
        assert_security_headers(response)


@pytest.mark.parametrize(
    "path",
    [
        "/unknown",
        "/story.json",
        "/app/content/story.json",
        "/content/story.json",
        "/docs/story.md",
        "/README.md",
        "/.git/config",
        "/.env",
        "/run/secrets/synthetic",
        "/private.PDF",
        "/static/",
        "/static/art/",
        "/static/missing.svg",
        "/static/story.js.map",
        "/static/.env",
        "/static/private.pdf",
        "/static/../content/story.json",
        "/static/%2e%2e/content/story.json",
        "/static/%252e%252e/content/story.json",
        "/static/..%2f..%2fREADME.md",
        "/static/%2e%2e%5ccontent%5cstory.json",
        "/static/story.js%00.svg",
    ],
)
def test_private_sources_and_traversal_are_not_served(client, path):
    response = client.get(path, query_string={"canary": "synthetic-private-marker"})
    assert response.status_code == 404
    assert response.headers["Cache-Control"] == "no-store"
    assert b"synthetic-private-marker" not in response.data
    assert b"That trail is not on this map" in response.data
    assert_security_headers(response)


@pytest.mark.parametrize(
    "host",
    ["evil.invalid", "pranavprem.com.evil.invalid", "www.pranavprem.com", "portfolio", "[::1]"],
)
def test_invalid_hosts_are_rejected_without_reflection(client, host):
    response = client.get("/", headers={"Host": host})
    assert response.status_code == 400
    assert host.encode() not in response.data
    assert_security_headers(response)


@pytest.mark.parametrize("size", [0, 1024, 1025, 100_000])
def test_declared_body_limit_is_enforced_even_for_unread_get(client, size):
    for path in ("/", "/healthz", "/static/story.css"):
        response = client.get(path, environ_overrides={"CONTENT_LENGTH": str(size)})
        assert response.status_code == (413 if size > 1024 else 200)
        assert_security_headers(response)
    response = client.head("/", environ_overrides={"CONTENT_LENGTH": str(size)})
    assert response.status_code == (413 if size > 1024 else 200)
    assert response.data == b""


def test_queries_and_forwarded_headers_cannot_customize_output(client, parse_html, caplog):
    plain = client.get("/")
    response = client.get(
        "/",
        query_string={
            "template": "<script>synthetic-marker</script>",
            "url": "https://evil.invalid",
        },
        headers={
            "Forwarded": 'host="evil.invalid";proto=https;for=192.0.2.5',
            "X-Forwarded-Host": "evil.invalid",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "192.0.2.5",
            "Origin": "https://evil.invalid",
            "Referer": "https://evil.invalid/synthetic-marker",
        },
    )
    assert response.status_code == 200
    assert response.data == plain.data
    assert "Location" not in response.headers
    document = parse_html(response.get_data(as_text=True))
    assert document.select("link", rel="canonical") == [
        {"rel": "canonical", "href": "https://pranavprem.com/"}
    ]
    assert "synthetic-marker" not in caplog.text
    assert "evil.invalid" not in caplog.text
    assert (
        client.get(
            "/", headers={"Host": "evil.invalid", "X-Forwarded-Host": "pranavprem.com"}
        ).status_code
        == 400
    )


@pytest.mark.parametrize(
    ("mode", "hsts", "expected"),
    [
        ("development", False, None),
        ("development", True, None),
        ("production", False, None),
        ("production", True, "max-age=31536000"),
    ],
)
def test_production_hosts_and_opt_in_hsts(app, mode, hsts, expected):
    client = create_app({"PORTFOLIO_ENV": mode, "PORTFOLIO_HSTS": hsts}).test_client()
    for path in ("/", "/healthz", "/static/story.js", "/missing"):
        response = client.get(path, base_url="http://pranavprem.com")
        assert response.status_code == (404 if path == "/missing" else 200)
        assert response.headers.get("Strict-Transport-Security") == expected
        assert "Location" not in response.headers
        assert_security_headers(response)
    assert client.get("/", base_url="http://127.0.0.1").status_code == 200
    assert client.get("/", base_url="http://localhost").status_code == (
        200 if mode == "development" else 400
    )


@pytest.mark.parametrize(
    ("name", "value"), [("PORTFOLIO_ENV", "local"), ("PORTFOLIO_HSTS", "true")]
)
def test_invalid_environment_fails_startup(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        create_app()


def test_unexpected_error_is_generic_and_logs_are_sanitized(app, caplog, parse_html):
    def fail():
        raise RuntimeError("synthetic-sensitive-marker /run/secrets/synthetic")

    app.view_functions["index"] = fail
    with caplog.at_level(logging.ERROR):
        response = app.test_client().get(
            "/?synthetic-query", headers={"X-Canary": "synthetic-header"}
        )
    assert response.status_code == 500
    assert (
        "The story could not load. Try reloading later."
        in parse_html(response.get_data(as_text=True)).text
    )
    assert_security_headers(response)
    assert re.search(
        r"application_failure category=RuntimeError correlation_id=[a-f0-9]{32}", caplog.text
    )
    for canary in (
        "synthetic-sensitive-marker",
        "synthetic-query",
        "synthetic-header",
        "/run/secrets",
        "Traceback",
    ):
        assert canary not in caplog.text
        assert canary.encode() not in response.data
    assert all(record.exc_info is None for record in caplog.records)


def test_gunicorn_exception_logger_does_not_expand_request_or_exception(caplog):
    logger = object.__new__(SafeGunicornLogger)
    logger.error_log = logging.getLogger("synthetic-gunicorn")
    try:
        raise RuntimeError("synthetic-sensitive-marker")
    except RuntimeError:
        logger.exception("Failure on /synthetic-request: %s", "synthetic-header")
    assert re.search(
        r"worker_failure category=RuntimeError correlation_id=[a-f0-9]{32}", caplog.text
    )
    for canary in ("synthetic-sensitive-marker", "synthetic-request", "synthetic-header"):
        assert canary not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_server_html_is_complete_semantic_and_links_are_reviewed(
    client, app, story_document, game, parse_html
):
    document = parse_html(client.get("/").get_data(as_text=True))
    assert document.select("html")[0]["lang"] == "en"
    assert len(document.select("h1")) == len(document.select("main")) == 1
    stops = document.select("section", class_="stop")
    assert [stop["data-stop"] for stop in stops] == [
        "title",
        *(card["id"] for chapter in story_document["chapters"] for card in chapter["cards"]),
        "epilogue",
    ]
    assert len(document.select(class_="chapter-stats")) == 12
    assert len(document.select("li", **{"data-stat": "coding"})) == 1
    assert len([attrs for _, attrs in document.elements if "data-stat" in attrs]) == 5
    assert json.loads(document.select(id="journey")[0]["data-game"]) == game
    for chapter in story_document["chapters"]:
        assert chapter["heading"] in document.text
        assert chapter["period_label"] in document.text
        for card in chapter["cards"]:
            # A stop's first paragraph is its lead; the rest sit behind its disclosure.
            for paragraph in card["body"].split("\n\n"):
                assert paragraph in document.text
    for badge in story_document["badges"]:
        assert badge["label"] in document.text
    allowed_links = {
        "https://www.linkedin.com/in/pranavprem/",
        "https://github.com/pranavprem",
        "mailto:pranavprem93@gmail.com",
        "https://github.com/pranavprem/mediaserver",
        "https://github.com/pranavprem/homeassistant",
        "https://github.com/pranavprem/morpheus",
        "https://github.com/pranavprem/TasKing",
        "https://github.com/pranavprem/Spartanbot",
        "https://github.com/pranavprem/karmamining",
        "https://github.com/forcedotcom/einstein-bot-channel-connector/commits/master/?author=pranavprem",
    }
    for discovery in story_document["discoveries"]:
        assert discovery["heading"] in document.text
        assert " ".join(discovery["body"].split()) in document.text
        allowed_links.update(discovery["links"].values())
    allowed_links.update(
        "#moment-" + card["id"]
        for chapter in story_document["chapters"]
        for card in chapter["cards"]
    )
    allowed_links.update({"#epilogue", "#top"})
    assert {link["href"] for link in document.select("a")} == allowed_links
    assert len(document.select("a", href="https://github.com/pranavprem")) == 2
    stamps = [attrs for _, attrs in document.elements if "data-badge" in attrs]
    assert [stamp["data-badge"] for stamp in stamps] == [
        badge["id"] for badge in story_document["badges"]
    ]
    # The visual sheet repeats the per-stop stat lists, so only one is announced.
    assert document.select(id="sheet")[0]["aria-hidden"] == "true"
    assert not document.select(id="traveler")
    assert not document.select(id="companion")
    assert len(document.select(class_="object-sprite")) == 11
    # Sound was explicitly rejected by the owner; the page has no media at all.
    assert not document.select("audio") and not document.select("video")
    controls = document.select("button")
    assert len(controls) == 12
    assert all("hidden" in control for control in controls)
    assert sum("hotspot" in control["class"].split() for control in controls) == 11
    assert all(control.get("type") == "button" for control in controls)
    for tag, attrs in document.elements:
        assert tag not in {
            "input",
            "select",
            "textarea",
            "form",
            "iframe",
            "object",
            "embed",
            "style",
            "base",
        }
        assert not any(name.startswith("on") for name in attrs)
        assert "tabindex" not in attrs and "style" not in attrs
        assert attrs.get("role") not in {"button", "link", "application", "slider", "menu"}
        for name in ("src", "href"):
            if name in attrs and attrs.get("rel") != "canonical" and tag != "a":
                if tag == "use" and name == "href":
                    assert attrs[name] in {
                        "#object-controller",
                        "#object-backpack",
                        "#object-compass",
                        "#object-laptop",
                        "#object-java-mug",
                        "#object-automation-gear",
                        "#object-books",
                        "#object-toolkit",
                        "#object-cloud-terminal",
                        "#object-bot-console",
                        "#object-agent-nodes",
                        "#drift-cloud",
                        "#front-bush",
                        "#front-tuft",
                    }
                else:
                    assert attrs[name].startswith("/static/")
    script_url = f"/static/story.js?v={app.extensions['portfolio']['asset_versions']['story.js']}"
    assert document.select("script") == [{"type": "module", "src": script_url}]


def test_hostile_text_and_projection_remain_inert(app, story_document, parse_html):
    payload = '"><img src=x onerror=alert(1)></script><script>alert(2)</script>&{{7*7}}'
    card = story_document["chapters"][0]["cards"][0]
    card.update(body=payload, heading=payload, summary=payload)
    validate_story(story_document)
    story, game = prepare_story(story_document)
    # Even impossible authored IDs must be safely serialized by the template boundary.
    game["events"][0]["id"] = payload
    with app.test_request_context("/"):
        source = render_template("index.html", story=story, game=game)
    document = parse_html(source)
    assert payload in document.text
    assert payload not in source
    assert json.loads(document.select(id="journey")[0]["data-game"]) == game
    script_url = f"/static/story.js?v={app.extensions['portfolio']['asset_versions']['story.js']}"
    assert document.select("script") == [{"type": "module", "src": script_url}]
    assert not document.select("img", src="x")
    assert not any(name.startswith("on") for _, attrs in document.elements for name in attrs)


def test_route_leads_and_disclosures_are_server_rendered(client, parse_html, story_document):
    source = client.get("/").get_data(as_text=True)
    document = parse_html(source)
    cards = [card for chapter in story_document["chapters"] for card in chapter["cards"]]
    route = re.search(r'<nav class="route" id="route"[^>]*>(.*?)</nav>', source, re.S)
    assert route is not None
    assert [link["href"] for link in parse_html(route[1]).select("a")] == [
        *("#moment-" + card["id"] for card in cards),
        "#epilogue",
    ]
    # The route is a plain list until the script reveals its toggle; every story
    # disclosure starts open so the document is complete before, or without, it.
    toggle = document.select("button", id="route-toggle")[0]
    assert "hidden" in toggle and toggle["aria-controls"] == "route-list"
    assert len(document.select("ol", id="route-list")) == 1
    disclosures = document.select("details", class_="more") + document.select(
        "details", class_="extra"
    )
    assert len(document.select("details", class_="extra")) == 11
    assert all("open" in disclosure for disclosure in disclosures)
    for card in cards:
        paragraphs = card["body"].split("\n\n")
        for index in range(len(paragraphs)):
            assert len(document.select(id=f"beat-{card['id']}-{index}")) == 1
        assert "lead" in document.select(id=f"beat-{card['id']}-0")[0]["class"].split()
    for index in range(4):
        assert len(document.select(id=f"beat-epilogue-{index}")) == 1


def test_rendered_source_claims_keep_authorized_scope(client, parse_html):
    text = parse_html(client.get("/").get_data(as_text=True)).text
    assert re.search(r"I scored 110%, the maximum possible.*only student", text)
    assert re.search(r"Class 12 in the national top 0\.01% for CS", text)
    assert re.search(r"national top-ten finish in the 24-hour IEEE Xtreme", text)
    assert "I joined Salesforce in 2019" in text
    assert re.search(r"Jun-Aug 2018.*Google Hardware/Nest, during my MS", text)
    for invention in (
        r"extra[- ]credit",
        r"out of 100",
        r"all-time university record",
        r"IEEE Xtreme.{0,30}(?:seventh|eighth|7th|8th)",
        r"(?:Jan(?:uary)?|Mar(?:ch)?) 2019",
        r"(?:GRE|TOEFL)\s+(?:score[: ]*)?\d{2,3}",
    ):
        assert not re.search(invention, text, re.I), invention
    document = parse_html(client.get("/").get_data(as_text=True))
    # Include template callouts and badge descriptions, not just JSON fact lines.
    for match in re.finditer(r"2,?000\s*\+", document.text):
        context = document.text[max(0, match.start() - 90) : match.end() + 100]
        assert "Green Belt" in context
    assert not re.search(r"TasKing[^.!?]{0,100}(?:saved|returned)\s*2,?000", text)
    for phrase in (
        "enthusiasm, drive, and passion",
        "all-time high",
    ):
        assert phrase in text


def test_editorial_corrections_and_removed_robotic_copy(client, parse_html):
    text = parse_html(client.get("/").get_data(as_text=True)).text
    for phrase in (
        "computer science as a subject in 11th and 12th grade",
        "Being house captain introduced me to leadership, public speaking, and debate",
        "Growing up has just given me more money to fund it.",
        "So I have a Formula 1-style simulator now.",
        "public speaking, and debate",
        "seven wins in four years",
        "six months of Java training",
        "promptly made his TA",
        "Prof. Paul Nguyen's Cloud Technologies class "
        "(Docker, Kubernetes, and the AWS public cloud)",
        "I liked making Alexa skills and using AWS Lambda for serverless projects.",
        "Heroku was my PaaS of choice.",
        "We placed second.",
        "Alexa-powered project for the City of San Jose, "
        "using AWS Lambda for serverless processing",
        "imposter syndrome",
        "intoxicating",
        "moved to San Francisco",
        "Full-time work didn't have my internship's fixed end date",
        "During COVID, I had to find a pace I could keep up without burning myself out.",
        "Google Drive and iCloud",
        "40% PLA",
        "MakerWorld",
        "Bambu Studio",
        "Autodesk Fusion",
        "dengue",
        "hospital for a month",
        "few weeks before my Class 12 final exams",
        "irrespective of how many people wanted to hear my opinions",
        "minibosses",
        "on-premise SAP data center",
        "Banking red tape",
        "Gotta catch 'em all",
        "you guessed it",
        "This was becoming a bit of a trend",
        "HSDI (HSBC Software Development India)",
        "This was the work I wanted",
        "engineers far better than me",
        "back in San Jose",
        "Argo CD",
        "99.99% availability",
        "100% of customer traffic",
        "from Heroku to multisubstrate",
        "multisubstrate public-cloud instances",
        "public API",
        "public Slack connector",
        "Einstein Copilot",
        "configurable AI agent",
        "Atlas Reasoning Engine",
        "I work on its Atlas Reasoning Engine",
        "AgentScript",
        "more deterministic in an LLM world",
        "voice, MCP, native context, memory",
        "agentic runtime",
        "async processing",
        "long-running turns, actions, and sessions",
        "Salesforce CRM data",
        "work assistant and coding harness",
        "For my wages, I build systems that connect Salesforce CRM data to the agent platform",
        "But for fun, I build things for my house.",
        "secretly cosplaying as a sysadmin",
        "OpenClaw and Hermes agents maintain each other",
        "human-in-the-loop credential layer",
    ):
        assert phrase in text, phrase
    document = parse_html(client.get("/").get_data(as_text=True))
    assert any(
        tag == "img" and attrs.get("src", "").startswith("/static/art/pla-robot.svg?v=")
        for tag, attrs in document.elements
    )
    for rejected in (
        "CUSR",
        "Dragonstone Pizzeria",
        "explored chatbots, pizza ordering, rail tickets, and Reddit data",
        "The lucky part was finding my thing early: computer science and C/C++.",
        "Growing up has done very little to fix any of this.",
        "House captain introduced me",
        "found public speaking and debate",
        "entered the BE",
        "a culture with matching whimsy",
        "new cadence of contribution",
        "Useful, but not the main quest.",
        "built Nest performance monitoring in Python/Dremel and automatic Jira issues",
        "one small unplug",
        "the next resident, via",
        "spend six hours making it",
        "A SCROLL-PLAY AUTOBIOGRAPHY",
        "CHARACTER SNAPSHOT",
        "not a medical chart",
        "people are not programs",
        "inventory was tiny",
        "Even good engines need rest",
        "Progress isn't always a level-up",
        "I burnt out",
        "proposal was rejected",
        "That was huge",
        "I love my job",
        "Right where I want to be",
        "Naturally, I kept the list",
        "Java Topper",
        "I like making cool things",
        "Leadership came early",
        "understanding of my team",
        "new people to learn from",
        "Automancy",
        "Python Passport",
        "Cloud Scholar",
        "Stock firmware was apparently insufficient",
        "My first sworn enemy was a mosquito",
        "youngest Rising Star nominee at 21",
        "Chat Alchemist",
        "Bender voice",
        "Nothing hidden here. The main quest has the useful bit.",
        "DISCOVERY LOG",
        "I enjoy connecting Salesforce CRM data to the agent platform",
        "Memory and local AI",
        "OpenMemory",
        "Qdrant",
        "speech, image, and voice services locally",
    ):
        assert rejected not in text, rejected
    assert not re.search(r"\bshit\b", text, re.I)


def test_hobby_list_and_retired_repository_removal_are_server_rendered(client, parse_html):
    source = client.get("/").get_data(as_text=True)
    hobby = re.search(r'<details[^>]+id="discovery-hobbies"[^>]*>(.*?)</details>', source, re.S)
    assert hobby is not None
    listing = re.search(r'<ul class="extra-list">(.*?)</ul>', hobby[1], re.S)
    assert listing is not None
    document = parse_html(listing[1])
    assert len(document.select("li")) == 11
    assert document.text.endswith("Making lists. You may have noticed.")
    assert "Formula 1" not in document.text
    for retired in ("local-ai", "openmemory-local", "qdrant-nas", "neo-services"):
        assert retired not in source
    github_links = {
        item["href"]
        for item in parse_html(source).select("a")
        if item.get("href", "").startswith("https://github.com/")
    }
    assert "https://github.com/pranavprem" in github_links
    assert len(github_links - {"https://github.com/pranavprem"}) == 13


def test_scene_hotspots_and_extras_are_server_rendered(
    client, parse_html, quest_targets, discovery_positions
):
    document = parse_html(client.get("/").get_data(as_text=True))
    tiles = document.select("img", class_="tile")
    assert [tile["data-tile"] for tile in tiles] == [
        "goa",
        "pune",
        "san-jose",
        "bay-area",
        "san-jose-home",
    ]
    assert all(
        tile["src"].startswith(f"/static/art/{tile['data-tile']}.svg?v=") and tile["alt"] == ""
        for tile in tiles
    )
    assert len(document.select(class_="postcard")) == 13
    hotspots = document.select(class_="hotspot")
    assert {
        item["data-extra-target"]: (float(item["data-x"]), float(item["data-y"]))
        for item in hotspots
    } == discovery_positions
    assert {item["data-extra-target"]: int(item["data-screen"]) for item in hotspots} == {
        quest: screen for quest, (kind, screen) in quest_targets.items() if kind == "discovery"
    }
    for item in hotspots:
        assert item["aria-controls"] == "discovery-" + item["data-extra-target"]
        assert len(document.select("details", id=item["aria-controls"])) == 1
        assert item["aria-label"].startswith("Extra: ")
    assert {
        (item["data-encounter"], item["data-tile"]) for item in document.select(class_="encounter")
    } == {("unexpected-detour", "goa"), ("fog-arrives", "bay-area")}


def test_discovery_and_log_copy_and_project_labels_are_autoescaped(app, story_document, parse_html):
    payload = '"><svg onload=alert(1)>'
    discovery = story_document["discoveries"][0]
    discovery.update(
        heading=payload,
        body=payload,
        summary=payload,
        list_items=[payload],
        links={payload: "https://github.com/pranavprem/TasKing"},
    )
    validate_story(story_document)
    story, game = prepare_story(story_document)
    with app.test_request_context("/"):
        source = render_template("index.html", story=story, game=game)
    document = parse_html(source)
    assert payload in document.text and payload not in source
    assert document.select("ul", class_="extra-list")
    assert not any(
        name.startswith("on") for _, attributes in document.elements for name in attributes
    )


def test_inline_project_links_cannot_execute_prose(app, story_document, parse_html):
    card = story_document["chapters"][5]["cards"][0]
    card["body"] = "Before TasKing <img src=x onerror=alert(1)> after.\n\nAnother paragraph."
    validate_story(story_document)
    story, game = prepare_story(story_document)
    with app.test_request_context("/"):
        source = render_template("index.html", story=story, game=game)
    document = parse_html(source)
    assert "<img src=x onerror=alert(1)>" in document.text
    assert not document.select("img", src="x")
    assert document.select("a", href="https://github.com/pranavprem/TasKing")


def test_multiple_project_links_escape_prose_in_any_order(app, story_document, parse_html):
    card = next(chapter for chapter in story_document["chapters"] if chapter["id"] == "sjsu")[
        "cards"
    ][0]
    payload = "<img src=x onerror=alert(1)>"
    card["body"] = f"Karma Mining {payload} and SpartanBot."
    card["beat_labels"] = ["Projects"]
    validate_story(story_document)
    story, game = prepare_story(story_document)
    with app.test_request_context("/"):
        source = render_template("index.html", story=story, game=game)
    paragraph = re.search(r'<p[^>]+id="beat-sjsu-unlocked-0"[^>]*>(.*?)</p>', source, re.S)
    assert paragraph is not None
    document = parse_html(paragraph[1])
    assert document.text == card["body"]
    assert [link["href"] for link in document.select("a")] == [
        "https://github.com/pranavprem/karmamining",
        "https://github.com/pranavprem/Spartanbot",
    ]
    assert not document.select("img")
    assert payload not in source
