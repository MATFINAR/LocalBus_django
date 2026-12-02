"""Alertas de operación para la empresa (AlertaEmpresa): situaciones que la empresa debe atender y que los pasajeros
no ven (un bus fuera de su ruta, un turno que no arrancó, una alerta de pasajero sin revisar...).

- `revisar(empresa)` mira cómo va la operación en este momento y deja las alertas al día: crea las nuevas, actualiza
  las que siguen y resuelve las que ya pasaron (la empresa no las resuelve a mano: se cierran cuando se arregla lo
  que las causó, p. ej. el bus vuelve a la ruta o se leen los mensajes). No hay una tarea programada: se llama (como mucho cada
  `SEGUNDOS_ENTRE_REVISIONES`) al abrir páginas de la empresa, al pedir la lista y cuando un bus envía su ubicación.
- Cada situación tiene una `clave` (p. ej. «fuera_ruta:bus:12»): mientras dure, no se repite el aviso.
"""
import logging
import math
from collections import defaultdict
from datetime import timedelta

from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.db.models import Count, Max, Min, Q, Value
from django.db.models.functions import Coalesce
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .models import Alerta, AlertaEmpresa, Bus, Mensaje, Ruta, Turno, UbicacionBus
from .permisos import admin_empresa_required
from .utils.horas import hora12

logger = logging.getLogger(__name__)

SEGUNDOS_ENTRE_REVISIONES = 30

FUERA_RUTA_METROS = 200
FUERA_RUTA_MINUTOS = 2
DETENIDO_MINUTOS = 10
DETENIDO_METROS = 50
TERMINAL_METROS = 300          # cerca del inicio, el retorno o el fin un bus puede esperar o hacer fila
SIN_SENAL_MINUTOS = 5
TURNO_SIN_INICIAR_MINUTOS = 10
RETRASO_FACTOR = 1.3           # la vuelta tarda un 30 % más de lo normal...
RETRASO_MARGEN_MINUTOS = 5     # ...y al menos 5 minutos más
PASO_POR_INICIO_METROS = 200
AMONTONADOS_METROS = 300
AMONTONADOS_GRADOS = 45        # van en el mismo sentido
HUECO_FACTOR = 2               # sin salidas en el doble de la frecuencia
REPORTES_MINIMO = 3
REPORTES_MINUTOS = 60
MENSAJE_MINUTOS = 10
ALERTA_SIN_REVISAR_MINUTOS = 10
ALERTA_EN_PROCESO_HORAS = 24
VENTANA_MAXIMA = timedelta(hours=4)  # lo más atrás que se busca el paso de un bus por el inicio

HORAS_EJEMPLO = 24             # las de ejemplo (comando alertas_empresa_ejemplo) se cierran solas al día
CAMPOS = ('tipo', 'descripcion', 'ruta_id', 'bus_id', 'conductor_id', 'alerta_id', 'latitud', 'longitud')


# ================= REVISIÓN =================

def revisar_si_toca(empresa, segundos=SEGUNDOS_ENTRE_REVISIONES):
    """Revisa la operación si no se revisó en los últimos `segundos`. Nunca falla: un error aquí no debe tumbar
    la página ni la app del conductor."""
    if empresa is None or not cache.add(f'alertas_empresa:{empresa.pk}', 1, segundos):
        return False
    try:
        revisar(empresa)
    except Exception:
        logger.exception('No se pudo revisar la operación de la empresa %s', empresa.pk)
    return True


def revisar(empresa, ahora=None):
    ahora = ahora or timezone.now()
    situaciones = {}
    for s in detectar(empresa, ahora):
        situaciones.setdefault(s['clave'], s)
    _sincronizar(empresa, situaciones, ahora)


def _sincronizar(empresa, situaciones, ahora):
    # Las de ejemplo (comando alertas_empresa_ejemplo) no son situaciones reales: no se normalizan
    abiertas = {a.clave: a for a in AlertaEmpresa.objects.filter(empresa=empresa, vigente=True)
                .exclude(clave__startswith='ejemplo:')}
    for clave, s in situaciones.items():
        campos = {k: s.get(k) for k in CAMPOS}
        campos['descripcion'] = campos['descripcion'][:300]
        alerta = abiertas.pop(clave, None)
        if alerta is None:
            try:
                with transaction.atomic():
                    AlertaEmpresa.objects.create(empresa=empresa, clave=clave, **campos)
            except IntegrityError:
                pass  # otra revisión al mismo tiempo ya la creó
            continue
        cambios = [k for k, v in campos.items() if getattr(alerta, k) != v]
        if cambios:
            for k in cambios:
                setattr(alerta, k, campos[k])
            alerta.save(update_fields=cambios + ['actualizada'])

    # Lo que ya no pasa quedó resuelto: el aviso se cierra solo (no hay botón para resolverlo a mano)
    _cerrar(list(abiertas.values()) + list(_ejemplos_atendidos(empresa, ahora)), ahora)
    # Un aviso que ya no está vigente siempre está resuelto. Versiones anteriores dejaban algunos abiertos (al
    # «volver a abrir» o marcar vista uno que ya había pasado), y como la revisión solo mira los vigentes, no se
    # cerraban nunca
    (AlertaEmpresa.objects.filter(empresa=empresa, vigente=False).exclude(estado='Resuelta')
     .update(estado='Resuelta', resuelta=Coalesce('normalizada', Value(ahora)), actualizada=ahora))


def _cerrar(alertas, ahora):
    for alerta in alertas:
        alerta.vigente = False
        alerta.normalizada = ahora
        campos = ['vigente', 'normalizada', 'actualizada']
        if alerta.estado != 'Resuelta':
            alerta.estado, alerta.resuelta = 'Resuelta', ahora
            campos += ['estado', 'resuelta']
        alerta.save(update_fields=campos)


def _ejemplos_atendidos(empresa, ahora):
    """Las de ejemplo no salen de la operación, pero se cierran como las reales cuando se atiende su alerta de
    pasajero (se publica, resuelve o descarta), y si no, al día de creadas. La de mensaje se cierra al abrir el chat."""
    return (AlertaEmpresa.objects.filter(empresa=empresa, vigente=True, clave__startswith='ejemplo:')
            .filter(Q(creada__lte=ahora - timedelta(hours=HORAS_EJEMPLO))
                    | Q(tipo='alerta_sin_revisar') & ~Q(alerta__estado='Pendiente')
                    | Q(tipo='alerta_en_proceso') & ~Q(alerta__estado='En_proceso')))


# ================= DETECCIÓN =================

def _metros(a, b):
    """Distancia entre dos (lat, lng) (haversine)."""
    lat1, lng1, lat2, lng2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def _rumbo(a, b):
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    dl = math.radians(b[1] - a[1])
    y = math.sin(dl) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def _pos(p):
    return p['latitud'], p['longitud']


def _cerca_de_terminal(ruta, punto):
    terminales = [ruta.punto_origen, ruta.punto_destino, None if ruta.fin_es_origen else ruta.punto_fin]
    return any(t is not None and _metros(punto, (t.y, t.x)) <= TERMINAL_METROS for t in terminales)


def _quien(turno):
    return f'El bus {turno.bus.placa} ({turno.conductor.nombre}, ruta {turno.ruta.codigo})'


def _minutos(delta):
    return max(1, round(delta.total_seconds() / 60))


def _texto_minutos(minutos):
    """45 min · 1 h 40 min · 30 h · 3 días."""
    if minutos < 60:
        return f'{minutos} min'
    if minutos < 6 * 60:
        horas, resto = divmod(minutos, 60)
        return f'{horas} h {resto} min' if resto else f'{horas} h'
    if minutos < 48 * 60:
        return f'{round(minutos / 60)} h'
    return f'{minutos // (24 * 60)} días'


def detectar(empresa, ahora):
    """Situaciones de ahora: [{clave, tipo, descripcion, ruta_id, bus_id, ...}]."""
    situaciones = []
    situaciones += _de_la_operacion(empresa, ahora)
    situaciones += _de_los_pasajeros(empresa, ahora)
    situaciones += _de_los_mensajes(empresa, ahora)
    return situaciones


def _distancias_a_la_ruta(ids):
    """{id de UbicacionBus: (metros al recorrido, metros al traslado o None)}."""
    if not ids:
        return {}
    ub, ru = UbicacionBus._meta.db_table, Ruta._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(
            f'SELECT u.id, ST_Distance(r.geometria_ruta::geography, p.g), ST_Distance(r.geometria_regreso::geography, p.g) '
            f'FROM {ub} u JOIN {ru} r ON r.id_ruta = u.ruta_id, '
            f'LATERAL (SELECT ST_SetSRID(ST_MakePoint(u.longitud, u.latitud), 4326)::geography AS g) p '
            f'WHERE u.id = ANY(%s) AND r.geometria_ruta IS NOT NULL', [list(ids)])
        return {fila[0]: (fila[1], fila[2]) for fila in cursor.fetchall()}


def _pasos_por_el_inicio(buses, desde):
    """[(bus, ruta, último momento a 200 m o menos del inicio de la ruta)] desde `desde`."""
    if not buses:
        return []
    ub, ru = UbicacionBus._meta.db_table, Ruta._meta.db_table
    with connection.cursor() as cursor:
        cursor.execute(
            f'SELECT u.bus_id, u.ruta_id, MAX(u.timestamp) FROM {ub} u JOIN {ru} r ON r.id_ruta = u.ruta_id '
            f'WHERE u.bus_id = ANY(%s) AND u.timestamp >= %s AND r.punto_origen IS NOT NULL '
            f'AND ST_DWithin(ST_SetSRID(ST_MakePoint(u.longitud, u.latitud), 4326)::geography, '
            f'r.punto_origen::geography, %s) GROUP BY u.bus_id, u.ruta_id',
            [list(buses), desde, PASO_POR_INICIO_METROS])
        return cursor.fetchall()


def _de_la_operacion(empresa, ahora):
    """Buses y rutas con turno en este momento."""
    turnos = [t for t in Turno.vigentes(ahora)
              .filter(ruta__empresa=empresa, ruta__habilitado=True, bus__habilitado=True, conductor__habilitado=True)
              .select_related('bus', 'ruta', 'conductor')
              if not t.ruta.fuera_de_servicio]  # ruta pausada a propósito: sus turnos no corren
    if not turnos:
        return []
    for t in turnos:
        jornada = t.jornada_actual(ahora)
        t.desde = jornada[0] if jornada else t.inicio
    por_bus = {t.bus_id: t for t in turnos}

    # Primer y último punto de cada bus desde que empezó el primer turno
    resumen = {fila['bus_id']: fila for fila in UbicacionBus.objects
               .filter(bus_id__in=por_bus, timestamp__gte=min(t.desde for t in turnos))
               .values('bus_id').annotate(primero=Min('timestamp'), ultimo=Max('timestamp'))}
    # Los puntos de los últimos minutos, en orden
    puntos = defaultdict(list)
    for p in (UbicacionBus.objects
              .filter(bus_id__in=por_bus, timestamp__gte=ahora - timedelta(minutes=DETENIDO_MINUTOS + 2))
              .order_by('timestamp')
              .values('id', 'bus_id', 'ruta_id', 'latitud', 'longitud', 'en_traslado', 'timestamp')):
        if p['timestamp'] >= por_bus[p['bus_id']].desde:
            puntos[p['bus_id']].append(p)
    distancias = _distancias_a_la_ruta(
        p['id'] for lista in puntos.values() for p in lista
        if p['timestamp'] >= ahora - timedelta(minutes=FUERA_RUTA_MINUTOS))

    situaciones = []
    en_servicio = []   # turnos cuyo bus está enviando su ubicación ahora
    for t in turnos:
        base = {'ruta_id': t.ruta_id, 'bus_id': t.bus_id, 'conductor_id': t.conductor_id}
        datos = resumen.get(t.bus_id)
        ultimo = datos['ultimo'] if datos else None
        if ultimo is None or ultimo < t.desde:
            if ahora - t.desde >= timedelta(minutes=TURNO_SIN_INICIAR_MINUTOS):
                situaciones.append({
                    **base, 'tipo': 'turno_sin_iniciar',
                    'clave': f'turno_sin_iniciar:{t.pk}:{timezone.localtime(t.desde):%Y%m%d%H%M}',
                    'descripcion': f'{t.conductor.nombre} debía empezar hace {_texto_minutos(_minutos(ahora - t.desde))} '
                                   f'con el bus {t.bus.placa} en la ruta {t.ruta.codigo}, y el bus aún no envía su '
                                   f'ubicación.'})
            continue
        if ahora - ultimo >= timedelta(minutes=SIN_SENAL_MINUTOS):
            situaciones.append({
                **base, 'tipo': 'sin_senal', 'clave': f'sin_senal:bus:{t.bus_id}',
                'descripcion': f'{_quien(t)} no envía su ubicación hace '
                               f'{_texto_minutos(_minutos(ahora - ultimo))}, en pleno turno.'})
            continue

        propios = puntos.get(t.bus_id, [])
        actual = propios[-1] if propios and ahora - propios[-1]['timestamp'] <= timedelta(minutes=1) else None
        if actual is None:
            continue
        t.actual, t.primero = actual, max(datos['primero'], t.desde)
        en_servicio.append(t)
        donde = {'latitud': actual['latitud'], 'longitud': actual['longitud']}

        # Fuera de la ruta: todos los puntos de los últimos 2 minutos lejos del recorrido (y del traslado)
        ventana = [p for p in propios if p['timestamp'] >= ahora - timedelta(minutes=FUERA_RUTA_MINUTOS)]
        lejos = [distancias.get(p['id']) for p in ventana]
        if (len(ventana) >= 3 and ventana[-1]['timestamp'] - ventana[0]['timestamp'] >= timedelta(seconds=60)
                and all(d and d[0] is not None and d[0] > FUERA_RUTA_METROS
                        and (d[1] is None or d[1] > FUERA_RUTA_METROS) for d in lejos)):
            situaciones.append({
                **base, **donde, 'tipo': 'fuera_ruta', 'clave': f'fuera_ruta:bus:{t.bus_id}',
                'descripcion': f'{_quien(t)} lleva más de {FUERA_RUTA_MINUTOS} min fuera del recorrido. '
                               f'Ahora está a {round(lejos[-1][0])} m de la ruta.'})

        # Detenido: lleva 10 minutos transmitiendo sin moverse, lejos del inicio, el retorno y el fin
        quieto = [p for p in propios if p['timestamp'] >= ahora - timedelta(minutes=DETENIDO_MINUTOS)]
        if (propios[0]['timestamp'] <= ahora - timedelta(minutes=DETENIDO_MINUTOS) and not actual['en_traslado']
                and max(_metros(_pos(actual), _pos(p)) for p in quieto) < DETENIDO_METROS
                and not _cerca_de_terminal(t.ruta, _pos(actual))):
            situaciones.append({
                **base, **donde, 'tipo': 'detenido', 'clave': f'detenido:bus:{t.bus_id}',
                'descripcion': f'{_quien(t)} lleva más de {DETENIDO_MINUTOS} min detenido en el recorrido, '
                               f'lejos del inicio y del retorno.'})

    situaciones += _retrasos_y_huecos(turnos, en_servicio, ahora)
    situaciones += _amontonados(en_servicio, puntos)
    situaciones += _rutas_sin_buses(turnos, resumen, ahora)
    return situaciones


def _retrasos_y_huecos(turnos, en_servicio, ahora):
    """Retraso: un bus que no pasa por el inicio en más de lo que dura una vuelta (+30 %).
    Hueco: una ruta con 2 o más buses de la que no sale ninguno en el doble de su frecuencia."""
    rutas = {t.ruta_id: t.ruta for t in turnos if t.ruta.punto_origen is not None}
    Ruta._marcar_frecuencia(list(rutas.values()), ahora)
    pasos = _pasos_por_el_inicio({t.bus_id for t in turnos if t.ruta_id in rutas}, ahora - VENTANA_MAXIMA)
    paso_bus, paso_ruta = {}, {}
    for bus_id, ruta_id, momento in pasos:
        paso_bus[bus_id] = max(paso_bus.get(bus_id, momento), momento)
        paso_ruta[ruta_id] = max(paso_ruta.get(ruta_id, momento), momento)

    situaciones = []
    for t in en_servicio:
        vuelta = t.ruta.minutos_de_vuelta if t.ruta_id in rutas else 0
        if not vuelta:
            continue
        limite = timedelta(minutes=vuelta * RETRASO_FACTOR + RETRASO_MARGEN_MINUTOS)
        ultimo_paso = paso_bus.get(t.bus_id)
        # Lleva más que una vuelta larga transmitiendo, y en ese tiempo no ha pasado por el inicio
        if t.primero <= ahora - limite and limite <= VENTANA_MAXIMA and (ultimo_paso is None or ultimo_paso < ahora - limite):
            desde = f'hace {_texto_minutos(_minutos(ahora - ultimo_paso))}' if ultimo_paso else \
                f'en más de {_texto_minutos(_minutos(limite))}'
            situaciones.append({
                'ruta_id': t.ruta_id, 'bus_id': t.bus_id, 'conductor_id': t.conductor_id,
                'latitud': t.actual['latitud'], 'longitud': t.actual['longitud'],
                'tipo': 'retraso', 'clave': f'retraso:bus:{t.bus_id}',
                'descripcion': f'{_quien(t)} no pasa por el inicio {desde}; una vuelta completa toma unos '
                               f'{_texto_minutos(vuelta)}.'})

    por_ruta = defaultdict(list)
    for t in turnos:
        por_ruta[t.ruta_id].append(t)
    transmitiendo = {t.ruta_id for t in en_servicio}
    for ruta_id, ruta in rutas.items():
        frecuencia = getattr(ruta, 'frecuencia_minutos', None)
        if not frecuencia or len(por_ruta[ruta_id]) < 2 or ruta_id not in transmitiendo:
            continue
        limite = timedelta(minutes=max(frecuencia * HUECO_FACTOR, 10))
        servicio = min(t.desde for t in por_ruta[ruta_id])
        ultimo = paso_ruta.get(ruta_id)
        if servicio <= ahora - limite and limite <= VENTANA_MAXIMA and (ultimo is None or ultimo < ahora - limite):
            hace = f'hace {_texto_minutos(_minutos(ahora - ultimo))}' if ultimo else \
                f'en más de {_texto_minutos(_minutos(limite))}'
            situaciones.append({
                'ruta_id': ruta_id, 'tipo': 'hueco', 'clave': f'hueco:ruta:{ruta_id}',
                'descripcion': f'De la ruta {ruta.codigo} no sale ningún bus del inicio {hace}; hoy debería salir '
                               f'uno cada {_texto_minutos(frecuencia)}.'})
    return situaciones


def _amontonados(en_servicio, puntos):
    """Dos buses de la misma ruta a menos de 300 m, andando en el mismo sentido y lejos de las terminales."""
    andando = defaultdict(list)
    for t in en_servicio:
        actual = t.actual
        if actual['en_traslado'] or _cerca_de_terminal(t.ruta, _pos(actual)):
            continue
        antes = [p for p in puntos[t.bus_id] if p['timestamp'] <= actual['timestamp'] - timedelta(seconds=30)]
        if not antes or _metros(_pos(antes[-1]), _pos(actual)) < 30:
            continue  # quieto: no se sabe hacia dónde va
        t.rumbo = _rumbo(_pos(antes[-1]), _pos(actual))
        andando[t.ruta_id].append(t)

    situaciones = []
    for lista in andando.values():
        lista.sort(key=lambda t: t.bus.placa)
        for i, a in enumerate(lista):
            for b in lista[i + 1:]:
                metros = _metros(_pos(a.actual), _pos(b.actual))
                giro = abs(a.rumbo - b.rumbo) % 360
                if metros < AMONTONADOS_METROS and min(giro, 360 - giro) <= AMONTONADOS_GRADOS:
                    situaciones.append({
                        'ruta_id': a.ruta_id, 'bus_id': a.bus_id,
                        'latitud': (a.actual['latitud'] + b.actual['latitud']) / 2,
                        'longitud': (a.actual['longitud'] + b.actual['longitud']) / 2,
                        'tipo': 'amontonados',
                        'clave': f'amontonados:{a.ruta_id}:{min(a.bus_id, b.bus_id)}-{max(a.bus_id, b.bus_id)}',
                        'descripcion': f'Los buses {a.bus.placa} y {b.bus.placa} de la ruta {a.ruta.codigo} van a '
                                       f'{round(metros)} m uno del otro, en el mismo sentido.'})
    return situaciones


def _rutas_sin_buses(turnos, resumen, ahora):
    """Rutas con 2 o más turnos en curso hace 10 minutos o más en las que ningún bus envía su ubicación. Con un
    solo turno ya avisa el del bus (sin señal o turno que no arrancó)."""
    por_ruta = defaultdict(list)
    for t in turnos:
        por_ruta[t.ruta_id].append(t)
    situaciones = []
    for ruta_id, lista in por_ruta.items():
        if len(lista) < 2 or min(t.desde for t in lista) > ahora - timedelta(minutes=TURNO_SIN_INICIAR_MINUTOS):
            continue
        recientes = [t for t in lista if resumen.get(t.bus_id)
                     and resumen[t.bus_id]['ultimo'] >= max(t.desde, ahora - timedelta(minutes=SIN_SENAL_MINUTOS))]
        if not recientes:
            ruta = lista[0].ruta
            situaciones.append({
                'ruta_id': ruta_id, 'tipo': 'ruta_sin_buses', 'clave': f'ruta_sin_buses:{ruta_id}',
                'descripcion': f'La ruta {ruta.codigo} · {ruta.nombre} tiene {len(lista)} turnos en curso, pero '
                               f'ningún bus está enviando su ubicación.'})
    return situaciones


def _de_los_pasajeros(empresa, ahora):
    situaciones = []
    # Muchos reportes de pasajeros en la misma ruta en la última hora
    for fila in (Alerta.objects.filter(ruta__empresa=empresa, usuario__isnull=False,
                                       fecha_creacion__gte=ahora - timedelta(minutes=REPORTES_MINUTOS))
                 .exclude(motivo_descarte='spam')
                 .values('ruta_id', 'ruta__codigo', 'ruta__nombre').annotate(total=Count('pk'))
                 .filter(total__gte=REPORTES_MINIMO)):
        situaciones.append({
            'ruta_id': fila['ruta_id'], 'tipo': 'muchos_reportes', 'clave': f'muchos_reportes:{fila["ruta_id"]}',
            'descripcion': f'{fila["total"]} reportes de pasajeros en la ruta {fila["ruta__codigo"]} · '
                           f'{fila["ruta__nombre"]} en la última hora.'})

    principales = Alerta.objects.filter(ruta__empresa=empresa, alerta_principal__isnull=True).select_related('ruta')
    # Reportes de pasajeros que nadie ha publicado ni descartado en 10 minutos
    for alerta in principales.filter(estado='Pendiente',
                                     fecha_creacion__lte=ahora - timedelta(minutes=ALERTA_SIN_REVISAR_MINUTOS)):
        situaciones.append({
            'ruta_id': alerta.ruta_id, 'alerta_id': alerta.pk, 'latitud': alerta.latitud,
            'longitud': alerta.longitud, 'tipo': 'alerta_sin_revisar', 'clave': f'alerta_sin_revisar:{alerta.pk}',
            'descripcion': f'«{alerta.descripcion[:120]}» (ruta {alerta.ruta.codigo}) lleva '
                           f'{_texto_minutos(_minutos(ahora - alerta.fecha_creacion))} pendiente: publícala, '
                           f'resuélvela o descártala.'})
    # En proceso hace más de 24 horas (las que tienen duración se cierran solas al vencer)
    for alerta in principales.filter(estado='En_proceso', vence_en__isnull=True,
                                     fecha_publicacion__lte=ahora - timedelta(hours=ALERTA_EN_PROCESO_HORAS)):
        situaciones.append({
            'ruta_id': alerta.ruta_id, 'alerta_id': alerta.pk, 'latitud': alerta.latitud,
            'longitud': alerta.longitud, 'tipo': 'alerta_en_proceso', 'clave': f'alerta_en_proceso:{alerta.pk}',
            'descripcion': f'«{alerta.descripcion[:120]}» (ruta {alerta.ruta.codigo}) lleva '
                           f'{_texto_minutos(_minutos(ahora - alerta.fecha_publicacion))} en proceso. '
                           f'Revisa si ya se resolvió.'})
    return situaciones


def _de_los_mensajes(empresa, ahora):
    situaciones = []
    for fila in (Mensaje.objects.filter(conductor__empresa=empresa, de_empresa=False, leido__isnull=True)
                 .values('conductor_id', 'conductor__nombre').annotate(total=Count('pk'), primero=Min('creado'))
                 .filter(primero__lte=ahora - timedelta(minutes=MENSAJE_MINUTOS))):
        total = fila['total']
        situaciones.append({
            'conductor_id': fila['conductor_id'], 'tipo': 'mensaje_sin_leer',
            'clave': f'mensaje_sin_leer:{fila["conductor_id"]}',
            'descripcion': f'{fila["conductor__nombre"]} tiene {total} mensaje{"s" if total > 1 else ""} sin leer; '
                           f'el primero hace {_texto_minutos(_minutos(ahora - fila["primero"]))}.'})
    return situaciones


# ================= PÁGINA DE ALERTAS (empresa) =================

HORAS_RESUELTAS = 24  # las resueltas se siguen viendo un día


def abiertas(empresa):
    return AlertaEmpresa.objects.filter(empresa=empresa).exclude(estado='Resuelta')


def contar_nuevas(empresa):
    return abiertas(empresa).filter(estado='Nueva').count() if empresa else 0


# Avisos sobre un bus o un turno: se ofrece escribirle o llamar al conductor desde el aviso
CON_CONDUCTOR = {'fuera_ruta', 'detenido', 'sin_senal', 'turno_sin_iniciar', 'retraso', 'mensaje_sin_leer'}
# Avisos de una ruta entera: el mapa muestra los buses que tienen turno en ella
DE_LA_RUTA = {'hueco', 'ruta_sin_buses'}


def _buses_del_aviso(a, ahora=None):
    """Buses que muestra el mapa: el del aviso; si están amontonados, el otro (va en la clave); y si el aviso es de
    toda la ruta, los que tienen turno en ella ahora."""
    ids = {a.bus_id} if a.bus_id else set()
    if a.tipo == 'amontonados':
        ids |= {int(x) for x in a.clave.rsplit(':', 1)[-1].split('-') if x.isdigit()}
    if a.tipo in DE_LA_RUTA and a.ruta_id:
        ids |= set(Turno.vigentes(ahora or timezone.now()).filter(ruta_id=a.ruta_id).values_list('bus_id', flat=True))
    return ids


def _contacto(conductor, placa=''):
    return {'id': conductor.pk, 'nombre': conductor.nombre, 'telefono': conductor.telefono or '', 'placa': placa}


def _conductores_amontonados(alertas, ahora):
    """{id de bus: contacto de su conductor de turno} de los buses amontonados (el aviso no guarda los dos)."""
    ids = set()
    for a in alertas:
        if a.tipo == 'amontonados' and a.vigente:
            ids |= _buses_del_aviso(a)
    if not ids:
        return {}
    return {t.bus_id: _contacto(t.conductor, t.bus.placa)
            for t in Turno.vigentes(ahora).filter(bus_id__in=ids).select_related('conductor', 'bus')}


def _como_dict(a, amontonados=None):
    tiene_ruta = bool(a.ruta_id and a.ruta.geometria_ruta)
    # A quién escribir o llamar desde el aviso
    conductores = []
    if a.conductor_id and a.tipo in CON_CONDUCTOR:
        conductores = [_contacto(a.conductor, a.bus.placa if a.bus_id else '')]
    elif a.tipo == 'amontonados' and amontonados:
        conductores = sorted((amontonados[b] for b in _buses_del_aviso(a) if b in amontonados),
                             key=lambda c: c['placa'])
    return {
        'id': a.pk, 'tipo': a.tipo, 'tipo_texto': a.get_tipo_display(), 'critica': a.critica,
        'descripcion': a.descripcion, 'estado': a.estado, 'vigente': a.vigente,
        'creada': timezone.localtime(a.creada).isoformat(),
        'normalizada': timezone.localtime(a.normalizada).isoformat() if a.normalizada else None,
        'resuelta': timezone.localtime(a.resuelta).isoformat() if a.resuelta else None,
        'ruta': {'id': a.ruta_id, 'codigo': a.ruta.codigo, 'nombre': a.ruta.nombre} if a.ruta_id else None,
        'bus': a.bus.placa if a.bus_id else '',
        'conductor': a.conductor.nombre if a.conductor_id else '',
        # Qué se puede hacer desde el aviso sin salir de la pestaña
        'conductores': conductores,
        'alerta': a.alerta_id,
        'mapa': tiene_ruta or a.latitud is not None or bool(a.bus_id) or a.tipo == 'amontonados',
        'latitud': a.latitud, 'longitud': a.longitud,
    }


@admin_empresa_required
@require_GET
def lista(request):
    """?ahora=1 revisa sin esperar los 30 s (después de que la empresa atiende algo desde la pestaña)."""
    if request.GET.get('ahora') == '1':
        cache.set(f'alertas_empresa:{request.empresa.pk}', 1, SEGUNDOS_ENTRE_REVISIONES)
        revisar(request.empresa)
    else:
        revisar_si_toca(request.empresa)
    desde = timezone.now() - timedelta(hours=HORAS_RESUELTAS)
    filas = (AlertaEmpresa.objects.filter(empresa=request.empresa)
             .filter(~Q(estado='Resuelta') | Q(resuelta__gte=desde))
             .select_related('ruta', 'bus', 'conductor')
             .order_by('creada'))
    alertas = sorted(filas, key=lambda a: (a.estado == 'Resuelta', not a.vigente, not a.critica,
                                          a.estado != 'Nueva', -a.creada.timestamp()))[:200]
    amontonados = _conductores_amontonados(alertas, timezone.now())
    return JsonResponse({'alertas': [_como_dict(a, amontonados) for a in alertas],
                         'nuevas': sum(1 for a in alertas if a.estado == 'Nueva')})


@admin_empresa_required
@require_POST
def cambiar_estado(request, id_alerta):
    """estado=Vista: la empresa ya vio el aviso. Varias a la vez con ids=1,2,3 en vez del id de la URL (id 0). No se
    resuelven a mano: se resuelven solas cuando se arregla lo que las causó."""
    if request.POST.get('estado') != 'Vista':
        return JsonResponse({'error': 'Los avisos se resuelven solos cuando se arregla lo que los causó.'}, status=400)
    ids = [id_alerta] if id_alerta else [int(i) for i in request.POST.get('ids', '').split(',') if i.isdigit()]
    filas = AlertaEmpresa.objects.filter(empresa=request.empresa, pk__in=ids)
    if not ids or not filas.exists():
        return JsonResponse({'error': 'Esa alerta no existe.'}, status=404)
    filas.filter(estado='Nueva').update(estado='Vista', actualizada=timezone.now())
    return JsonResponse({'ok': True, 'nuevas': contar_nuevas(request.empresa)})


MINUTOS_POSICION = 15   # posición de un bus que se muestra en el mapa del aviso


@admin_empresa_required
@require_GET
def mapa(request, id_alerta):
    """Lo que dibuja el mapa del aviso: la ruta (con el traslado, si tiene), dónde se detectó o se reportó, y la
    última posición de sus buses (si transmitieron en los últimos 15 minutos)."""
    a = AlertaEmpresa.objects.filter(empresa=request.empresa, pk=id_alerta).select_related('ruta').first()
    if a is None:
        return JsonResponse({'error': 'Esa alerta no existe.'}, status=404)
    ruta = None
    if a.ruta_id and a.ruta.geometria_ruta:
        r = a.ruta
        ruta = {
            'id': r.pk, 'codigo': r.codigo, 'nombre': r.nombre,
            'linea': [[round(lat, 6), round(lng, 6)] for lng, lat in r.geometria_ruta.coords],
            'retorno': r.indice_retorno if r.tiene_vuelta else None,
            'traslado': [[round(lat, 6), round(lng, 6)] for lng, lat in r.get_coordenadas_regreso()],
        }
    buses = []
    ids = _buses_del_aviso(a)
    if ids:
        hace = timezone.now() - timedelta(minutes=MINUTOS_POSICION)
        for p in (UbicacionBus.objects.filter(bus_id__in=ids, bus__empresa=request.empresa, timestamp__gte=hace)
                  .order_by('bus_id', '-timestamp').distinct('bus_id')
                  .values('bus__placa', 'latitud', 'longitud', 'timestamp')):
            buses.append({'placa': p['bus__placa'], 'latitud': p['latitud'], 'longitud': p['longitud'],
                          'hora': hora12(p['timestamp'])})
    # Los del aviso que no han enviado su ubicación hace rato (el mapa lo dice en vez de no mostrarlos)
    con_posicion = {b['placa'] for b in buses}
    sin_ubicacion = sorted(set(Bus.objects.filter(pk__in=ids, empresa=request.empresa)
                               .values_list('placa', flat=True)) - con_posicion)
    punto = None
    if a.latitud is not None:
        punto = {'latitud': a.latitud, 'longitud': a.longitud,
                 'texto': 'Dónde se reportó' if a.alerta_id else 'Dónde se detectó'}
    return JsonResponse({'ruta': ruta, 'buses': buses, 'sin_ubicacion': sin_ubicacion, 'punto': punto,
                         'minutos': MINUTOS_POSICION})


CHAT_ULTIMOS = 30


@admin_empresa_required
@require_GET
def chat(request, id_conductor):
    """Los últimos mensajes con un conductor, para responderle desde el aviso. Al abrirlo quedan leídos (igual que
    en Mensajes); los siguientes llegan por /mensajes/<id>/nuevos/ y se envían por /mensajes/<id>/enviar/."""
    from .mensajes import _marcar_leidos  # aquí y no arriba: mensajes importa views, que importa este módulo
    conductor = request.empresa.conductores.filter(pk=id_conductor).first()
    if conductor is None:
        return JsonResponse({'error': 'Ese conductor no es de tu empresa.'}, status=404)
    _marcar_leidos(conductor)
    # El aviso de ejemplo de «mensaje sin leer» de este conductor también queda atendido
    _cerrar(AlertaEmpresa.objects.filter(empresa=request.empresa, vigente=True, tipo='mensaje_sin_leer',
                                         conductor=conductor, clave__startswith='ejemplo:'), timezone.now())
    todos =Mensaje.objects.filter(conductor=conductor).select_related('difusion').order_by('-creado', '-id_mensaje')
    ultimos = list(todos[:CHAT_ULTIMOS + 1])
    return JsonResponse({
        'conductor': {'id': conductor.pk, 'nombre': conductor.nombre, 'telefono': conductor.telefono,
                      'habilitado': conductor.habilitado},
        'mensajes': [m.como_dict() for m in reversed(ultimos[:CHAT_ULTIMOS])],
        'hay_mas': len(ultimos) > CHAT_ULTIMOS,
    })
