"""Tests de la comprobacion de coherencia de las tasas que escribe el sync.

Que se comprueba:

1. Que una tasa escrita y releida como esta bien NO avisa de nada.
2. Que una tasa cuya columna `rate` no coincide con su `company_rate` avisa
   del ANCLAJE roto (el caso real de Corporacion Garmont del 02/12/2026).
3. Que una tasa contable distinta de la del BCV avisa de que no se pudo
   escribir.
4. Que se(localiza la fila que ancla a la empresa (la de su MONEDA con un
   `rate` distinto de 1).
"""
from odoo_sync import anclajes_rotos, avisos_de_la_tasa


class TestAnclajesRotos:
    def test_una_empresa_sana_no_tiene_anclajes_rotos(self):
        # La fila de la moneda de la empresa con rate = 1 es la de referencia.
        filas = [
            {"id": 1, "name": "2026-07-21", "rate": 1.0},
            {"id": 2, "name": "2026-12-02", "rate": 1.0},
        ]
        assert anclajes_rotos(filas) == []

    def test_detecta_la_fila_con_el_rate_distinto_de_1(self):
        # El caso real de Garmont: la fila de USD del 21/07/2026 con la
        # inversa de la tasa de ese dia.
        filas = [
            {"id": 77, "name": "2026-07-21", "rate": 0.0013564287942704448},
        ]
        rotos = anclajes_rotos(filas)
        assert len(rotos) == 1
        assert rotos[0]["id"] == 77

    def test_solo_importa_la_fila_mas_reciente(self):
        # Odoo usa la fila MAS RECIENTE por fecha: si esa vale 1, el anclaje
        # es 1 y todo esta bien, aunque haya filas viejas raras.
        filas = [
            {"id": 77, "name": "2026-07-21", "rate": 0.0013564287942704448},
            {"id": 80, "name": "2026-12-02", "rate": 1.0},
        ]
        assert anclajes_rotos(filas) == []

    def test_avisa_si_la_mas_reciente_esta_rota(self):
        filas = [
            {"id": 77, "name": "2026-07-21", "rate": 1.0},
            {"id": 80, "name": "2026-12-02", "rate": 0.0013564287942704448},
        ]
        rotos = anclajes_rotos(filas)
        assert len(rotos) == 1
        assert rotos[0]["id"] == 80


class TestAvisosDeLaTasa:
    def test_una_tasa_coherente_no_avisa(self):
        assert avisos_de_la_tasa("Garmont", "VEF", "2026-12-02", {"rate": 1068, "company_rate": 1068}, 1068) == []

    def test_avisa_si_el_anclaje_esta_roto(self):
        # El caso real: la contabilidad bien (1068) pero el `rate` con el
        # factor del anclaje roto.
        avisos = avisos_de_la_tasa(
            "Corporacion Garmont",
            "VEF",
            "2026-12-02",
            {"rate": 1.448665952280835, "company_rate": 1068},
            1068,
        )
        assert len(avisos) == 1
        assert "ANCLAJE" in avisos[0]
        assert "0.00135643" in avisos[0]
        # Dice QUE hay que hacer.
        assert "reparar-tasas-vef-garmont" in avisos[0]

    def test_avisa_si_la_tasa_contable_no_es_la_del_bcv(self):
        avisos = avisos_de_la_tasa(
            "Corporacion Garmont",
            "VEF",
            "2026-12-02",
            {"rate": 1.448665952280835, "company_rate": 1000},
            1068,
        )
        assert len(avisos) == 1
        assert "no se ha podido escribir" in avisos[0]

    def test_el_aviso_dice_que_fila_anza_la_empresa(self):
        anclas = [{"id": 77, "name": "2026-07-21", "rate": 0.0013564287942704448}]
        avisos = avisos_de_la_tasa(
            "Corporacion Garmont",
            "VEF",
            "2026-12-02",
            {"rate": 1.448665952280835, "company_rate": 1068},
            1068,
            anclas,
        )
        assert "#77" in avisos[0]
        assert "2026-07-21" in avisos[0]
