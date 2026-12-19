"""Qué días de un historial de precios se le mandan al celular.

Un gráfico de un año en el ancho de un teléfono no necesita 365 puntos. Se guarda:
  - los últimos DIAS_DIARIOS días, uno por día (rango 1M y cambio semanal del Dashboard);
  - hasta DIAS_INTERMEDIOS, tres por semana (martes, jueves y domingo, o el último con datos);
  - hasta un año, uno por semana;
  - más viejo, uno por mes.
Un año queda en menos de 100 puntos. Dentro del año cada grupo está contenido en el siguiente y
conserva su último día, así que el resultado de ayer sirve de punto de partida para el de hoy: da lo
mismo que espaciar el historial completo, salvo algún punto de más en el borde entre dos tramos.
"""

from datetime import date

DIAS_DIARIOS = 30
DIAS_INTERMEDIOS = 90
DIAS_UN_ANIO = 366


def _grupo(dia, hoy):
    antiguedad = (hoy - dia).days
    if antiguedad < DIAS_DIARIOS:
        return ("dia", dia)
    anio, semana, dia_semana = dia.isocalendar()
    if antiguedad < DIAS_INTERMEDIOS:
        return ("tramo", anio, semana, 0 if dia_semana <= 2 else 1 if dia_semana <= 4 else 2)
    if antiguedad < DIAS_UN_ANIO:
        return ("semana", anio, semana)
    return ("mes", dia.year, dia.month)


def fechas_a_conservar(fechas, hoy):
    """Las fechas ("YYYY-MM-DD") que quedan de [fechas], ordenadas; [hoy] es un date."""
    ultima = {}
    for fecha in sorted(fechas):
        ultima[_grupo(date.fromisoformat(fecha), hoy)] = fecha
    return sorted(ultima.values())
