import re
from pathlib import Path

WEB = Path(__file__).parent.parent / "web"


def test_every_function_called_in_app_js_is_defined():
    """Brak node w CI, więc prosta kontrola statyczna (wyłapała usunięcie `subscribeLink` przy edycji)."""
    js = (WEB / "app.js").read_text("utf-8")
    defined = set(re.findall(r"(?:function\s+|const\s+)(\w+)\s*(?:\(|=)", js))
    called_in_main = re.search(r"async function main\(\) \{(.*?)\n\}\n\nmain\(\)", js, re.S).group(1)
    builtins = {"if", "catch", "for", "while", "fetch", "prompt", "setTimeout", "Promise", "URL", "Set", "Date",
                "Error"}
    # tylko wywołania bez obiektu (bez `.metoda(`) oraz funkcje przekazywane do step("…", nazwa)
    names = re.findall(r"(?<![.\w])([a-zA-Z_]\w*)\(", called_in_main)
    names += re.findall(r'step\("[^"]+", (\w+)\)', called_in_main)
    assert {"subscribeLink", "chips", "cal", "next"} <= set(names)
    for name in names:
        assert name in defined or name in builtins, f"app.js woła niezdefiniowaną funkcję {name}"


def test_startup_survives_a_failing_step_and_shows_the_error():
    """iPhone (22.12.2026): strona zatrzymała się po linku subskrypcji na „Ładowanie…”. Każdy krok startu
    ma własny try/catch, a błąd jest pokazany na stronie z przyciskiem czyszczenia pamięci podręcznej."""
    js = (WEB / "app.js").read_text("utf-8")
    assert "function step(" in js and "showStartupErrors()" in js and "resetSiteCache" in js
    sw = (WEB / "sw.js").read_text("utf-8")
    assert 'cache: "reload"' in sw


def test_index_references_existing_assets_and_dom_ids_used_by_script():
    html = (WEB / "index.html").read_text("utf-8")
    for asset in re.findall(r'(?:src|href)="((?!https?:)[^"#]+)"', html):
        assert (WEB / asset).exists(), asset
    js = (WEB / "app.js").read_text("utf-8")
    ids = set(re.findall(r'\$\("(\w+)"\)', js))
    assert ids <= set(re.findall(r'id="(\w+)"', html)), ids - set(re.findall(r'id="(\w+)"', html))


def test_audit_2026_12_07_frontend_fixes_stay_in_place():
    """Regresje z audytu: liczba mnoga w pasku „Dziś”, komunikat przy braku danych, zawijanie długich ciągów,
    polska strona 404 bez obcych zasobów, podgląd linku."""
    js = (WEB / "app.js").read_text("utf-8")
    assert "Dziś: ${t.length} ${plural(t.length)}" in js
    assert "LOAD_FAILED = true" in js and "if (LOAD_FAILED)" in js
    css = (WEB / "style.css").read_text("utf-8")
    assert re.search(r"\.next div[^{]*\{overflow-wrap:anywhere\}", css)
    page404 = (WEB / "404.html").read_text("utf-8")
    assert 'lang="pl"' in page404 and "/radomsko-events/" in page404
    assert not re.search(r'<link[^>]+href="https?://|\ssrc="https?://', page404)  # 404 nie ma linków kanonicznych
    html = (WEB / "index.html").read_text("utf-8")
    assert 'property="og:title"' in html and 'rel="canonical"' in html


def test_polish_plural_rule_matches_expectations():
    """Ta sama reguła co `plural` w app.js, sprawdzona na przykładach."""
    js = (WEB / "app.js").read_text("utf-8")
    assert 'n % 10 >= 2 && n % 10 <= 4 && !(n % 100 >= 12 && n % 100 <= 14) ? "wydarzenia" : "wydarzeń"' in js

    def plural(n):
        if n == 1:
            return "wydarzenie"
        return "wydarzenia" if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else "wydarzeń"
    assert [plural(n) for n in (0, 1, 2, 4, 5, 7, 12, 14, 22, 25)] == [
        "wydarzeń", "wydarzenie", "wydarzenia", "wydarzenia", "wydarzeń", "wydarzeń", "wydarzeń", "wydarzeń",
        "wydarzenia", "wydarzeń"]


def test_dom_insertions_never_get_raw_strings():
    """Rozszerzenia Safari podmieniające append/replaceChildren wywracały się na zwykłym tekście
    (iPhone 22.12.2026: filtry i kalendarz). Tekst przechodzi przez node() albo atrybut `text` w el()."""
    js = (WEB / "app.js").read_text("utf-8")
    assert "n.append(node(c))" in js
    for m in re.finditer(r"\.(?:append|replaceChildren|prepend)\(", js):
        depth, i, top = 1, m.end(), []
        while depth:  # tylko argumenty najwyższego poziomu (bez treści zagnieżdżonych wywołań)
            ch = js[i]
            depth += {"(": 1, ")": -1}.get(ch, 0)
            top.append(ch if depth == 1 or (depth == 2 and ch == "(") else "")
            i += 1
        args = "".join(top)
        assert not re.search(r'(^|,)\s*[`"\']', args), f"surowy tekst w wywołaniu: {js[m.start():i]}"
