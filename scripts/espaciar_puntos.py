"""Qué días de un historial de precios se le mandan al celular.

Un gráfico de un año en el ancho de un teléfono no necesita 365 puntos. Se guarda:
  - los últimos DIAS_DIARIOS días, uno por día (rangos 1M y 3M, cambio semanal del Dashboard);
  - hasta un año, uno por semana (el último con datos de cada semana);
  - más viejo, uno por mes.
Un año queda en unos 130 puntos. Dentro del año cada grupo está contenido en el siguiente y
conserva su último día, así que el resultado de ayer sirve de punto de partida para el de hoy: da lo
mismo que espaciar el historial completo, salvo algún punto de más en el borde entre dos tramos.
"""

from datetime import date

DIAS_DIARIOS = 90
DIAS_UN_ANIO = 366


def _grupo(dia, hoy):
    antiguedad = (hoy - dia).days
    if antiguedad < DIAS_DIARIOS:
        return ("dia", dia)
    if antiguedad < DIAS_UN_ANIO:
        return ("semana", *dia.isocalendar()[:2])
    return ("mes", dia.year, dia.month)


def fechas_a_conservar(fechas, hoy):
    """Las fechas ("YYYY-MM-DD") que quedan de [fechas], ordenadas; [hoy] es un date."""
    ultima = {}
    for fecha in sorted(fechas):
        ultima[_grupo(date.fromisoformat(fecha), hoy)] = fecha
    return sorted(ultima.values())
