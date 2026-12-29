"""Pruebas de las mejoras de diciembre de 2026: índice liviano, juez de duplicados agrupado,
enlaces a las fichas e identificación del cliente HTTP."""

import json
import re
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from conftest import IAFalsa

from monitor import alertas, config
from monitor.almacen import Almacen
from monitor.curaduria import VeredictoDuplicado, VeredictoGrupo
from monitor.dedup import Deduplicador
from monitor.exportar import exportar
from monitor.http import ClienteHTTP
from monitor.ia import ErrorIA
from monitor.textos import a_iso, ahora

RAIZ = Path(__file__).resolve().parent.parent


def _ficha(ident, titulo="Condena por estafa", **extra):
    base = {"id": ident, "fuente": "mpf", "fuente_nombre": "MPF", "url": f"https://www.fiscales.gob.ar/{ident}",
            "prioridad": 88, "titulo": titulo, "bajada": "Bajada breve.", "tipo": "Fallo", "materia": "Penal",
            "holding": "La prescripción de la acción no operó.", "puntos_clave": ["Rige la Ley 27.802", "Plazo razonable"],
            "fecha": "2026-12-20T12:00:00+00:00", "ingresado": a_iso(ahora()), "fuentes_adicionales": []}
    return {**base, **extra}


class Juez(IAFalsa):
    """Responde lo que se le indique y cuenta las consultas."""

    def __init__(self, numero=0, confirma=True, falla=False):
        super().__init__()
        self.numero, self.confirma, self.falla = numero, confirma, falla

    def generar(self, *, sistema, contenido, esquema, temperatura=0.1):
        self.llamadas.append(esquema.__name__)
        if self.falla:
            raise ErrorIA("saturado")
        if esquema is VeredictoGrupo:
            return VeredictoGrupo(numero=self.numero, razon="r")
        return VeredictoDuplicado(es_mismo_hecho=self.confirma, razon="r")


def _dedup(tmp_path, ia, cuantas=3):
    almacen = Almacen(tmp_path)
    for i in range(cuantas):  # todas en la zona gris (similitud entre 0,80 y 0,95)
        almacen.agregar_novedad(_ficha(f"ficha{i}"), [0.88 - i / 100, 0.4, 0.0])
    return Deduplicador(almacen, ia, 21, 0.80, 0.95)


NUEVA = _ficha("nueva1", tribunal="Otro tribunal")


def test_varias_candidatas_se_resuelven_en_una_llamada(tmp_path):
    ia = Juez(numero=0)
    assert _dedup(tmp_path, ia).buscar(NUEVA, [1.0, 0.0, 0.0]) is None
    assert ia.llamadas == ["VeredictoGrupo"]  # antes: 3 llamadas


def test_una_coincidencia_se_confirma_de_a_dos(tmp_path):
    ia = Juez(numero=2)
    assert _dedup(tmp_path, ia).buscar(NUEVA, [1.0, 0.0, 0.0])["id"] == "ficha1"
    assert ia.llamadas == ["VeredictoGrupo", "VeredictoDuplicado"]
    assert _dedup(tmp_path, Juez(numero=2, confirma=False)).buscar(NUEVA, [1.0, 0.0, 0.0]) is None


@pytest.mark.parametrize("numero", [-1, 4, 99])
def test_un_numero_fuera_de_la_lista_no_fusiona(tmp_path, numero):
    assert _dedup(tmp_path, Juez(numero=numero)).buscar(NUEVA, [1.0, 0.0, 0.0]) is None


def test_juez_caido_publica_por_separado(tmp_path):
    assert _dedup(tmp_path, Juez(falla=True)).buscar(NUEVA, [1.0, 0.0, 0.0]) is None


def test_misma_norma_y_fecha_no_gasta_ia(tmp_path):
    ia = Juez()
    dedup = _dedup(tmp_path, ia, 0)
    dedup.almacen.agregar_novedad(_ficha("norma1", id_legal_norm="LEY 27802"), [1.0, 0.0, 0.0])
    assert dedup.buscar(_ficha("nueva2", id_legal_norm="LEY 27802"), None)["id"] == "norma1"
    assert ia.llamadas == []


def test_indice_liviano_y_detalle_por_dia(ajustes, tmp_path):
    almacen = Almacen(tmp_path)
    cobertura = {"fuente": "infobae", "fuente_nombre": "Infobae", "url": "https://www.infobae.com/x", "titulo": "t"}
    almacen.novedades = {"aaaaaa": _ficha("aaaaaa", fuentes_adicionales=[cobertura]),
                         "bbbbbb": _ficha("bbbbbb", fecha="2026-12-21T01:00:00+00:00"),
                         "cccccc": _ficha("cccccc", fecha=None)}
    exportar(almacen, ajustes)
    datos = ajustes.dir_sitio / "data"
    leer = lambda ruta: json.loads((datos / ruta).read_text(encoding="utf-8"))  # noqa: E731

    items = leer("indice.json")["items"]
    assert {i["id"] for i in items} == set(almacen.novedades)
    for item in items:
        assert item["parcial"] is True and "holding" not in item and "puntos_clave" not in item
        # Cada ficha del índice está completa en el archivo que el portal va a pedir.
        dia = (item.get("fecha") or item.get("ingresado"))[:10]
        completa = next(f for f in leer(f"detalle/{dia}.json")["items"] if f["id"] == item["id"])
        assert completa["holding"] and "parcial" not in completa
    assert next(i for i in items if i["id"] == "aaaaaa")["fuentes_adicionales"] == [{"fuente": "infobae"}]
    # El buscador sigue encontrando por el criterio, sin tildes ni puntos de miles.
    extra = leer("busqueda.json")["aaaaaa"].split()
    assert "prescripcion" in extra and "27802" in extra


def test_enlaces_del_rss_y_de_telegram_abren_la_ficha(ajustes, tmp_path, monkeypatch):
    ajustes = replace(ajustes, portal_url="https://x.github.io/monitor", telegram_token="t", telegram_chat_id="1")
    almacen = Almacen(tmp_path)
    almacen.novedades = {"aaaaaa": _ficha("aaaaaa", alto_impacto=True)}
    exportar(almacen, ajustes)
    enlace = "https://x.github.io/monitor/#n-aaaaaa"
    assert f"<link>{enlace}</link>" in (ajustes.dir_sitio / "feed.xml").read_text(encoding="utf-8")
    enviados = []
    monkeypatch.setattr(alertas, "_enviar", lambda _a, texto: enviados.append(texto))
    alertas.notificar(ajustes, almacen, ["aaaaaa"])
    assert enlace in enviados[0]
    # Es el formato que reconoce el portal.
    patron = re.search(r"location\.hash\.match\(/(.+?)/i\)", (RAIZ / "site/assets/app.js").read_text(encoding="utf-8")).group(1)
    assert re.match(patron, "#" + enlace.split("#")[1], re.I)


def test_direccion_del_portal_se_deduce_en_actions(monkeypatch):
    monkeypatch.delenv("PORTAL_URL", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "MaxiFR/monitor-juridico")
    assert config.cargar_ajustes().portal_url == "https://maxifr.github.io/monitor-juridico"
    monkeypatch.setenv("PORTAL_URL", "")  # así llega una variable sin definir en el workflow
    assert config.cargar_ajustes().portal_url == "https://maxifr.github.io/monitor-juridico"
    monkeypatch.setenv("PORTAL_URL", "https://portal.example/")
    assert config.cargar_ajustes().portal_url == "https://portal.example"
    monkeypatch.delenv("PORTAL_URL")
    monkeypatch.delenv("GITHUB_REPOSITORY")
    assert config.cargar_ajustes().portal_url == ""


def test_se_identifica_y_respeta_robots():
    vistos = []

    def servidor(pedido):
        vistos.append(pedido.headers["user-agent"])
        if pedido.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: MonitorJuridicoAR\nDisallow: /privado\n\nUser-agent: *\nAllow: /\n")
        return httpx.Response(200, text="ok")

    http = ClienteHTTP(pausa=(0, 0))
    http._cliente = httpx.Client(headers=http._cliente.headers, transport=httpx.MockTransport(servidor))
    assert http.get("https://ejemplo.gob.ar/publico").text == "ok"
    assert not http.permitido("https://ejemplo.gob.ar/privado")
    assert all(v.startswith("MonitorJuridicoAR/1.0 (+https://github.com/") for v in vistos)
