from datetime import timedelta

from django.contrib.auth.models import User
from django.contrib.gis.geos import LineString
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import Administrador, Alerta, Empresa, Ruta, RutaAfectada, Usuario


def _linea(lon):
    """Trazado norte-sur en la longitud dada (0.001° ≈ 110 m)."""
    return LineString([(lon, 6.20), (lon, 6.21), (lon, 6.22)], srid=4326)


# Punto que marca la empresa en el mapa
PUNTO = {'latitud': 6.21, 'longitud': -75.570}


# Sin el manifiesto de collectstatic (producción usa ManifestStaticFilesStorage)
SIN_MANIFIESTO = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


@override_settings(ALLOWED_HOSTS=['testserver'], STORAGES=SIN_MANIFIESTO)
class RutasAfectadasTests(TestCase):
    """Una alerta afecta a varias rutas de la empresa y cada ruta tiene su propio estado."""

    @classmethod
    def setUpTestData(cls):
        cls.norte = Empresa.objects.create(nombre='Norte', nit='1')
        cls.sur = Empresa.objects.create(nombre='Sur', nit='2')
        cls.r1 = Ruta.objects.create(empresa=cls.norte, nombre='Uno', codigo='N1', origen='A', destino='B',
                                     geometria_ruta=_linea(-75.570))
        cls.r2 = Ruta.objects.create(empresa=cls.norte, nombre='Dos', codigo='N2', origen='A', destino='B',
                                     geometria_ruta=_linea(-75.571))
        cls.r3 = Ruta.objects.create(empresa=cls.norte, nombre='Tres', codigo='N3', origen='A', destino='B',
                                     geometria_ruta=_linea(-75.573))
        cls.lejos = Ruta.objects.create(empresa=cls.norte, nombre='Lejos', codigo='N4', origen='A', destino='B',
                                        geometria_ruta=_linea(-75.600))
        cls.s1 = Ruta.objects.create(empresa=cls.sur, nombre='Sur uno', codigo='S1', origen='A', destino='B',
                                     geometria_ruta=_linea(-75.5705))
        cls.admin_norte = User.objects.create_user('norte')
        Administrador.objects.create(user=cls.admin_norte, empresa=cls.norte)
        cls.admin_sur = User.objects.create_user('sur')
        Administrador.objects.create(user=cls.admin_sur, empresa=cls.sur)
        cls.pasajero = Usuario.objects.create(email='p@x.co', contrasena='x', nombre='Ana Pérez', nickName='ana')

    def empresa(self, user=None):
        self.client.force_login(user or self.admin_norte)
        return self.client

    def pasajero_cliente(self):
        sesion = self.client.session
        sesion['usuario_id'] = self.pasajero.pk
        sesion.save()
        return self.client

    def crear(self, estados, tipo='delay', **extra):
        datos = {'tipo': tipo, 'descripcion': 'Choque en la vía', 'rutas': [r.pk for r in estados], **PUNTO, **extra}
        datos.update({f'estado_{r.pk}': e for r, e in estados.items()})
        return self.empresa().post('/crearAlerta/', datos)

    # ---------- Crear ----------

    def test_crear_con_varias_rutas_y_estados(self):
        self.crear({self.r1: 'En_proceso', self.r2: 'Resuelta', self.r3: 'En_proceso'})
        alerta = Alerta.objects.get()
        self.assertEqual(alerta.estado, 'En_proceso')
        self.assertEqual(alerta.ruta, self.r1)
        self.assertEqual(dict(alerta.rutas_afectadas.values_list('ruta__codigo', 'estado')),
                         {'N1': 'En_proceso', 'N2': 'Resuelta', 'N3': 'En_proceso'})
        self.assertEqual({r.codigo for r in alerta.rutas_vigentes()}, {'N1', 'N3'})

    def test_todas_resueltas_deja_la_alerta_resuelta(self):
        self.crear({self.r1: 'Resuelta', self.r2: 'Resuelta'})
        self.assertEqual(Alerta.objects.get().estado, 'Resuelta')

    def test_principal_es_una_en_proceso_si_la_pedida_no_esta(self):
        self.crear({self.r1: 'Resuelta', self.r2: 'En_proceso'}, ruta=self.r3.pk)
        self.assertEqual(Alerta.objects.get().ruta, self.r2)

    def test_sin_rutas_o_con_rutas_ajenas_no_crea(self):
        self.empresa().post('/crearAlerta/', {'tipo': 'delay', 'descripcion': 'x'})
        self.crear({self.r1: 'En_proceso', self.s1: 'En_proceso'})
        self.assertFalse(Alerta.objects.exists())

    def test_estado_invalido_no_crea(self):
        self.crear({self.r1: 'Pendiente'})
        self.assertFalse(Alerta.objects.exists())

    # ---------- Revisar el reporte de un pasajero ----------

    def test_revisar_reporte_elige_rutas_y_absorbe_pendientes(self):
        reporte = Alerta.objects.create(usuario=self.pasajero, ruta=self.r1, tipo='delay', descripcion='Trancón',
                                        latitud=6.21, longitud=-75.570)
        otro = Alerta.objects.create(usuario=self.pasajero, ruta=self.r2, tipo='delay', descripcion='Igual',
                                     latitud=6.21, longitud=-75.571)
        self.empresa().post(f'/editarAlerta/{reporte.pk}/', {
            'ruta': self.r1.pk, 'tipo': 'delay', 'descripcion': 'Trancón', 'duracion': '',
            'rutas': [self.r1.pk, self.r2.pk], f'estado_{self.r1.pk}': 'En_proceso',
            f'estado_{self.r2.pk}': 'En_proceso'})
        reporte.refresh_from_db()
        otro.refresh_from_db()
        self.assertEqual(reporte.estado, 'En_proceso')
        self.assertEqual(reporte.rutas_afectadas.count(), 2)
        # El reporte pendiente de la otra ruta afectada se suma a la alerta publicada
        self.assertEqual((otro.alerta_principal_id, otro.estado), (reporte.pk, 'En_proceso'))

    def test_resolver_algunas_rutas_al_editar(self):
        self.crear({self.r1: 'En_proceso', self.r2: 'En_proceso', self.r3: 'En_proceso'})
        alerta = Alerta.objects.get()
        self.empresa().post(f'/editarAlerta/{alerta.pk}/', {
            'ruta': self.r1.pk, 'tipo': 'delay', 'descripcion': 'Choque en la vía', 'duracion': 'mantener', **PUNTO,
            'rutas': [self.r1.pk, self.r2.pk, self.r3.pk], f'estado_{self.r1.pk}': 'Resuelta',
            f'estado_{self.r2.pk}': 'Resuelta', f'estado_{self.r3.pk}': 'En_proceso'})
        alerta.refresh_from_db()
        self.assertEqual(alerta.estado, 'En_proceso')
        self.assertEqual([r.codigo for r in alerta.rutas_vigentes()], ['N3'])

    def test_quitar_ruta_al_editar(self):
        self.crear({self.r1: 'En_proceso', self.r2: 'En_proceso'})
        alerta = Alerta.objects.get()
        self.empresa().post(f'/editarAlerta/{alerta.pk}/', {
            'ruta': self.r1.pk, 'tipo': 'delay', 'descripcion': 'Choque en la vía', 'duracion': 'mantener', **PUNTO,
            'rutas': [self.r2.pk], f'estado_{self.r2.pk}': 'En_proceso'})
        alerta.refresh_from_db()
        self.assertEqual(alerta.ruta, self.r2)
        self.assertEqual(list(alerta.rutas_afectadas.values_list('ruta__codigo', flat=True)), ['N2'])

    # ---------- Cambiar el estado de toda la alerta ----------

    def test_marcar_resuelta_resuelve_todas_las_rutas(self):
        self.crear({self.r1: 'En_proceso', self.r2: 'En_proceso'})
        alerta = Alerta.objects.get()
        self.empresa().post(f'/estadoAlerta/{alerta.pk}/', {'estado': 'Resuelta'})
        self.assertEqual(set(alerta.rutas_afectadas.values_list('estado', flat=True)), {'Resuelta'})

    def test_publicar_reporte_sin_elegir_rutas_deja_la_principal(self):
        reporte = Alerta.objects.create(usuario=self.pasajero, ruta=self.r1, tipo='warning', descripcion='x')
        self.empresa().post(f'/estadoAlerta/{reporte.pk}/', {'estado': 'En_proceso'})
        self.assertEqual(list(reporte.rutas_afectadas.values_list('ruta_id', 'estado')),
                         [(self.r1.pk, 'En_proceso')])

    def test_al_vencer_se_resuelven_todas_las_rutas(self):
        self.crear({self.r1: 'En_proceso', self.r2: 'En_proceso'})
        alerta = Alerta.objects.get()
        Alerta.objects.filter(pk=alerta.pk).update(vence_en=timezone.now() - timedelta(minutes=1))
        Alerta.cerrar_vencidas()
        alerta.refresh_from_db()
        self.assertEqual(alerta.estado, 'Resuelta')
        self.assertEqual(set(alerta.rutas_afectadas.values_list('estado', flat=True)), {'Resuelta'})

    # ---------- Lo que ven los pasajeros ----------

    def test_aviso_del_mapa_sigue_en_las_rutas_en_proceso(self):
        self.crear({self.r1: 'Resuelta', self.r2: 'En_proceso'}, ruta=self.r1.pk)
        alerta = Alerta.objects.get()
        self.assertEqual(alerta.ruta, self.r1)  # la principal está resuelta en su ruta
        vigentes = Alerta.objects.filter(Alerta.vigente_en([self.r2.pk])).distinct()
        self.assertEqual(list(vigentes), [alerta])
        self.assertFalse(Alerta.objects.filter(Alerta.vigente_en([self.r1.pk])).exists())
        respuesta = self.client.get('/api/movil/mapa/')
        self.assertEqual([a['ruta'] for a in respuesta.json()['avisos']], ['Dos'])

    def test_pagina_publica_muestra_y_filtra_por_rutas_afectadas(self):
        self.crear({self.r1: 'En_proceso', self.r2: 'Resuelta', self.r3: 'En_proceso'})
        self.client.logout()
        html = self.client.get('/alertas/').content.decode()
        self.assertIn(f'data-rutas="{self.r1.pk},{self.r2.pk},{self.r3.pk}"', html)
        self.assertIn('al-placa--resuelta', html)
        self.assertIn('1 de 3 resuelta', html)

    def test_notificaciones_de_rutas_seguidas_incluyen_rutas_afectadas(self):
        self.pasajero.rutas_seguidas.set([self.r3])
        desde = (timezone.now() - timedelta(minutes=1)).isoformat()
        self.crear({self.r1: 'En_proceso', self.r3: 'En_proceso'})
        cliente = self.pasajero_cliente()
        datos = cliente.get('/api/alertas/', {'mias': '1', 'publicadas_desde': desde}).json()
        self.assertEqual(datos['count'], 1)
        self.assertEqual([r['codigo'] for r in datos['alertas'][0]['rutas']], ['N1', 'N3'])

    # ---------- Formulario de la empresa ----------

    def test_formulario_de_empresa_trae_la_lista_de_rutas(self):
        html = self.empresa().get('/alertas/').content.decode()
        self.assertIn('id="alertRutasTodas"', html)
        self.assertIn('id="alertRutasNinguna"', html)
        for ruta in (self.r1, self.r2, self.r3):
            self.assertIn(f'name="estado_{ruta.pk}"', html)
        self.assertNotIn(f'name="estado_{self.s1.pk}"', html)  # solo rutas propias

    # ---------- Punto en el mapa y radio de 500 m ----------

    def test_guarda_el_punto_que_marca_la_empresa(self):
        self.crear({self.r1: 'En_proceso'})
        alerta = Alerta.objects.get()
        self.assertEqual((alerta.latitud, alerta.longitud), (6.21, -75.570))
        self.assertIn(self.s1, alerta.rutas_cercanas.all())

    def test_sin_punto_o_con_ruta_a_mas_de_500_m_no_crea(self):
        self.crear({self.r1: 'En_proceso'}, latitud='', longitud='')
        self.crear({self.r1: 'En_proceso', self.lejos: 'En_proceso'})
        self.assertFalse(Alerta.objects.exists())

    def test_revisar_un_reporte_conserva_donde_se_reporto(self):
        reporte = Alerta.objects.create(usuario=self.pasajero, ruta=self.r1, tipo='delay', descripcion='x',
                                        latitud=6.21, longitud=-75.570)
        # Aunque el envío traiga otro punto, vale el del pasajero: la ruta lejana se rechaza
        self.empresa().post(f'/editarAlerta/{reporte.pk}/', {
            'ruta': self.r1.pk, 'tipo': 'delay', 'descripcion': 'x', 'duracion': '', 'rutas': [self.lejos.pk],
            f'estado_{self.lejos.pk}': 'En_proceso', 'latitud': 6.21, 'longitud': -75.600})
        reporte.refresh_from_db()
        self.assertEqual((reporte.estado, reporte.longitud), ('Pendiente', -75.570))

    def test_la_lista_de_la_empresa_solo_trae_sus_rutas_a_500_m(self):
        datos = self.empresa().get('/api/alertas/rutas-cercanas/', PUNTO).json()
        self.assertEqual({r['codigo'] for r in datos['rutas']}, {'N1', 'N2', 'N3'})

    def test_alerta_de_empresa_recibe_reportes_de_toda_la_ruta(self):
        self.crear({self.r1: 'En_proceso'})
        self.client.logout()
        self.pasajero_cliente().post('/crearAlerta/', {'ruta': self.r1.pk, 'tipo': 'delay', 'descripcion': 'lejos',
                                                       'latitud': 6.20, 'longitud': -75.570})
        self.assertEqual(Alerta.objects.get(descripcion='lejos').alerta_principal.empresa, self.norte)

    def test_pasajero_no_pasa_su_reporte_a_una_ruta_lejana(self):
        reporte = Alerta.objects.create(usuario=self.pasajero, ruta=self.r1, tipo='delay', descripcion='x',
                                        latitud=6.21, longitud=-75.570)
        self.pasajero_cliente().post(f'/editarAlerta/{reporte.pk}/', {
            'ruta': self.lejos.pk, 'tipo': 'delay', 'descripcion': 'x'})
        reporte.refresh_from_db()
        self.assertEqual(reporte.ruta, self.r1)

    # ---------- Avisos a otras empresas ----------

    def test_solo_las_demoras_se_avisan_a_otras_empresas(self):
        cliente = self.pasajero_cliente()
        for tipo, texto in (('delay', 'Demora cerca'), ('warning', 'Advertencia cerca')):
            cliente.post('/crearAlerta/', {'ruta': self.r1.pk, 'tipo': tipo, 'descripcion': texto,
                                           'latitud': 6.21, 'longitud': -75.570})
        self.assertEqual(Alerta.objects.get(descripcion='Advertencia cerca').rutas_cercanas.count(), 3)
        html = self.empresa(self.admin_sur).get('/alertas/').content.decode()
        self.assertIn('Demora cerca', html)
        self.assertNotIn('Advertencia cerca', html)


@override_settings(ALLOWED_HOSTS=['testserver'], STORAGES=SIN_MANIFIESTO)
class DemorasEnMapaTests(TestCase):
    """Al elegir una ruta en el mapa (web y app) se ven los puntos de las demoras que pueden afectarla."""

    @classmethod
    def setUpTestData(cls):
        cls.norte = Empresa.objects.create(nombre='Norte', nit='1')
        cls.sur = Empresa.objects.create(nombre='Sur', nit='2')
        cls.r1 = Ruta.objects.create(empresa=cls.norte, nombre='Uno', codigo='N1', origen='A', destino='B',
                                     geometria_ruta=_linea(-75.570))
        cls.r2 = Ruta.objects.create(empresa=cls.norte, nombre='Dos', codigo='N2', origen='A', destino='B',
                                     geometria_ruta=_linea(-75.573))   # a ~330 m
        cls.s1 = Ruta.objects.create(empresa=cls.sur, nombre='Sur uno', codigo='S1', origen='A', destino='B',
                                     geometria_ruta=_linea(-75.5705))
        cls.lejos = Ruta.objects.create(empresa=cls.norte, nombre='Lejos', codigo='N4', origen='A', destino='B',
                                        geometria_ruta=_linea(-75.600))  # a ~3 km
        cls.pasajero = Usuario.objects.create(email='p@x.co', contrasena='x', nombre='Ana Pérez', nickName='ana')

    def demora(self, **campos):
        datos = {'usuario': self.pasajero, 'ruta': self.r1, 'tipo': 'delay', 'descripcion': 'Trancón',
                 'estado': 'En_proceso', 'latitud': 6.2101234, 'longitud': -75.5701234, **campos}
        return Alerta.objects.create(**datos)

    def demoras(self):
        return self.client.get('/api/movil/mapa/').json()['demoras']

    def test_demora_afecta_su_ruta_y_las_que_pasan_a_500_m(self):
        self.demora()
        [punto] = self.demoras()
        self.assertEqual(set(punto['rutas']), {self.r1.pk, self.r2.pk, self.s1.pk})
        self.assertEqual(punto['directas'], [self.r1.pk])
        # El punto de un pasajero se publica redondeado (~110 m)
        self.assertEqual((punto['lat'], punto['lng']), (6.21, -75.57))

    def test_solo_demoras_publicadas_y_con_ubicacion(self):
        self.demora(tipo='warning', descripcion='Advertencia')
        self.demora(estado='Pendiente', descripcion='Sin revisar')
        self.demora(estado='Resuelta', descripcion='Ya pasó')
        self.demora(latitud=None, longitud=None, descripcion='Sin punto')
        self.assertEqual(self.demoras(), [])

    def test_reportes_sumados_son_puntos_de_la_misma_demora(self):
        principal = self.demora()
        Alerta.objects.create(usuario=self.pasajero, ruta=self.r1, tipo='delay', descripcion='Igual',
                              estado='En_proceso', alerta_principal=principal, latitud=6.218, longitud=-75.5735)
        puntos = self.demoras()
        self.assertEqual([p['alerta'] for p in puntos], [principal.pk, principal.pk])
        self.assertIn(self.r2.pk, puntos[1]['rutas'])

    def test_ruta_afectada_en_proceso_cuenta_aunque_este_lejos(self):
        alerta = self.demora(usuario=None, empresa=self.norte, descripcion='Desvío', latitud=6.21, longitud=-75.570)
        RutaAfectada.objects.create(alerta=alerta, ruta=self.r1, estado='En_proceso')
        RutaAfectada.objects.create(alerta=alerta, ruta=self.lejos, estado='En_proceso')
        [punto] = self.demoras()
        self.assertIn(self.lejos.pk, punto['rutas'])
        self.assertEqual(sorted(punto['directas']), sorted([self.r1.pk, self.lejos.pk]))
        # El punto que marca la empresa no se redondea
        self.assertEqual((punto['lat'], punto['lng']), (6.21, -75.570))

    def test_la_pagina_del_mapa_trae_las_demoras(self):
        self.demora()
        html = self.client.get('/').content.decode()
        self.assertIn('id="demoras-data"', html)
        self.assertIn('Trancón', html)


# ================= ALERTAS DE LA EMPRESA (core/alertas_empresa.py) =================

from io import StringIO

from django.core.cache import cache
from django.core.management import call_command

from . import alertas_empresa
from .models import AlertaEmpresa, Bus, Conductor, Mensaje, Turno, UbicacionBus


@override_settings(ALLOWED_HOSTS=['testserver'], STORAGES=SIN_MANIFIESTO)
class AlertasEmpresaTests(TestCase):
    """Cada situación de la operación sale como alerta de la empresa, una sola vez mientras dure."""

    @classmethod
    def setUpTestData(cls):
        cls.empresa = Empresa.objects.create(nombre='Norte', nit='10')
        cls.otra = Empresa.objects.create(nombre='Sur', nit='20')
        # Norte-sur de 6.20 a 6.22 (2,2 km): el inicio queda en 6.20. Vuelta de 40 min (solo ida trazada x 2)
        cls.ruta = Ruta.objects.create(empresa=cls.empresa, nombre='Centro', codigo='C1', origen='A', destino='B',
                                       geometria_ruta=_linea(-75.570), duracion_estimada_minutos=20)
        cls.bus = Bus.objects.create(empresa=cls.empresa, placa='AAA111')
        cls.bus2 = Bus.objects.create(empresa=cls.empresa, placa='BBB222')
        cls.conductor = Conductor.objects.create(empresa=cls.empresa, nombre='Luis', telefono='1', email='l@x.co',
                                                 cedula='1', contrasena='x')
        cls.conductor2 = Conductor.objects.create(empresa=cls.empresa, nombre='Eva', telefono='2', email='e@x.co',
                                                  cedula='2', contrasena='x')
        cls.admin = User.objects.create_user('admin_norte')
        Administrador.objects.create(user=cls.admin, empresa=cls.empresa)
        cls.admin_otra = User.objects.create_user('admin_sur')
        Administrador.objects.create(user=cls.admin_otra, empresa=cls.otra)
        cls.pasajero = Usuario.objects.create(email='q@x.co', contrasena='x', nombre='Ana', nickName='ana2')

    def setUp(self):
        cache.clear()
        self.ahora = timezone.now()

    def turno(self, hace_min, bus=None, conductor=None):
        return Turno.objects.create(conductor=conductor or self.conductor, bus=bus or self.bus, ruta=self.ruta,
                                    inicio=self.ahora - timedelta(minutes=hace_min),
                                    fin=self.ahora + timedelta(hours=4))

    def punto(self, lat, hace_seg, bus=None, lon=-75.570):
        p = UbicacionBus.objects.create(bus=bus or self.bus, ruta=self.ruta, latitud=lat, longitud=lon)
        UbicacionBus.objects.filter(pk=p.pk).update(timestamp=self.ahora - timedelta(seconds=hace_seg))

    def andando(self, desde_seg, hasta_seg=0, bus=None, lat=6.205, paso=0.0004, cada=10):
        """Puntos cada `cada` s subiendo hacia el norte por la ruta (`paso` grados entre puntos)."""
        for i, s in enumerate(range(desde_seg, hasta_seg - 1, -cada)):
            self.punto(lat + i * paso, s, bus)

    def revisar(self):
        alertas_empresa.revisar(self.empresa, self.ahora)
        return {a.tipo: a for a in AlertaEmpresa.objects.filter(empresa=self.empresa, vigente=True)}

    # ---------- Buses y turnos ----------
    def test_turno_que_no_arranco(self):
        self.turno(15)
        self.assertIn('turno_sin_iniciar', self.revisar())

    def test_turno_recien_empezado_no_avisa(self):
        self.turno(5)
        self.assertEqual(self.revisar(), {})

    def test_bus_sin_senal(self):
        self.turno(30)
        self.andando(1200, 420)
        tipos = self.revisar()
        self.assertIn('sin_senal', tipos)
        self.assertNotIn('turno_sin_iniciar', tipos)
        self.assertNotIn('ruta_sin_buses', tipos)   # con un solo turno basta el aviso del bus

    def test_ruta_sin_buses(self):
        self.turno(30)
        self.turno(30, bus=self.bus2, conductor=self.conductor2)
        self.andando(1200, 420)
        tipos = self.revisar()
        self.assertIn('ruta_sin_buses', tipos)
        self.assertIn('sin_senal', tipos)
        self.assertIn('turno_sin_iniciar', tipos)

    def test_bus_fuera_de_ruta_y_se_normaliza(self):
        self.turno(30)
        for s in (110, 80, 50, 20, 5):
            self.punto(6.21, s, lon=-75.575)   # ≈550 m al oeste de la ruta
        alerta = self.revisar()['fuera_ruta']
        self.assertIn('AAA111', alerta.descripcion)
        self.assertIsNotNone(alerta.latitud)

        self.punto(6.21, 0)                    # volvió a la ruta
        self.assertNotIn('fuera_ruta', self.revisar())
        alerta.refresh_from_db()
        self.assertFalse(alerta.vigente)
        self.assertIsNotNone(alerta.normalizada)
        self.assertEqual(alerta.estado, 'Resuelta')   # se resuelve sola: no hay que hacerlo a mano
        self.assertIsNotNone(alerta.resuelta)

    def test_un_desvio_corto_no_avisa(self):
        self.turno(30)
        self.punto(6.21, 20, lon=-75.575)
        self.punto(6.21, 5, lon=-75.575)
        self.assertNotIn('fuera_ruta', self.revisar())

    def test_bus_detenido_en_el_recorrido(self):
        self.turno(30)
        for s in range(660, -1, -30):
            self.punto(6.21, s)
        self.assertIn('detenido', self.revisar())

    def test_detenido_en_el_inicio_no_avisa(self):
        self.turno(30)
        for s in range(660, -1, -30):
            self.punto(6.2001, s)
        self.assertNotIn('detenido', self.revisar())

    def test_retraso_en_la_vuelta(self):
        self.turno(120)
        self.punto(6.2001, 70 * 60)                    # pasó por el inicio hace 70 min (la vuelta toma 40)
        self.andando(65 * 60, 0, cada=120, paso=0.0001)
        tipos = self.revisar()
        self.assertIn('retraso', tipos)
        self.assertIn('hace 1 h 10 min', tipos['retraso'].descripcion)

    def test_sin_retraso_si_paso_hace_poco(self):
        self.turno(120)
        self.andando(65 * 60, 0, cada=120, paso=0.0001)
        self.punto(6.2001, 20 * 60)
        self.assertNotIn('retraso', self.revisar())

    def test_buses_amontonados(self):
        self.turno(30)
        self.turno(30, bus=self.bus2, conductor=self.conductor2)
        self.andando(60, 0, lat=6.205)
        self.andando(60, 0, bus=self.bus2, lat=6.2058)   # ≈90 m detrás
        alerta = self.revisar()['amontonados']
        self.assertIn('AAA111', alerta.descripcion)
        self.assertIn('BBB222', alerta.descripcion)

    def test_hueco_entre_salidas(self):
        # Dos buses: sale uno cada 20 min; ninguno pasa por el inicio en más de 40
        self.turno(120)
        self.turno(120, bus=self.bus2, conductor=self.conductor2)
        self.andando(65 * 60, 0, cada=120, paso=0.0001)
        self.andando(65 * 60, 0, bus=self.bus2, lat=6.207, cada=120, paso=0.0001)
        self.assertIn('hueco', self.revisar())

    # ---------- Pasajeros y mensajes ----------
    def reporte(self, hace_min, **extra):
        a = Alerta.objects.create(usuario=self.pasajero, ruta=self.ruta, tipo='delay', descripcion='Trancón', **extra)
        Alerta.objects.filter(pk=a.pk).update(fecha_creacion=self.ahora - timedelta(minutes=hace_min))
        return a

    def test_muchos_reportes_en_una_hora(self):
        for m in (5, 20, 40):
            self.reporte(m, estado='Cancelada')
        self.assertIn('muchos_reportes', self.revisar())

    def test_alerta_sin_revisar_se_resuelve_sola_al_publicarla(self):
        reporte = self.reporte(15)
        alerta = self.revisar()['alerta_sin_revisar']
        self.assertEqual(alerta.alerta_id, reporte.pk)

        reporte.estado = 'En_proceso'
        reporte.save()
        self.assertNotIn('alerta_sin_revisar', self.revisar())
        alerta.refresh_from_db()
        self.assertEqual(alerta.estado, 'Resuelta')

    def test_reporte_reciente_no_avisa(self):
        self.reporte(5)
        self.assertNotIn('alerta_sin_revisar', self.revisar())

    def test_alerta_en_proceso_hace_mas_de_24_horas(self):
        a = Alerta.objects.create(empresa=self.empresa, ruta=self.ruta, tipo='warning', descripcion='Obra',
                                  estado='En_proceso')
        Alerta.objects.filter(pk=a.pk).update(fecha_publicacion=self.ahora - timedelta(hours=25))
        self.assertIn('alerta_en_proceso', self.revisar())

    def test_mensaje_sin_leer(self):
        m = Mensaje.objects.create(conductor=self.conductor, de_empresa=False, texto='Se pinchó una llanta')
        Mensaje.objects.filter(pk=m.pk).update(creado=self.ahora - timedelta(minutes=12))
        alerta = self.revisar()['mensaje_sin_leer']
        Mensaje.objects.filter(pk=m.pk).update(leido=self.ahora)
        self.revisar()
        alerta.refresh_from_db()
        self.assertEqual(alerta.estado, 'Resuelta')

    # ---------- Ciclo de vida ----------
    def test_no_se_repite_mientras_dura_aunque_se_vea(self):
        self.turno(15)
        self.revisar()
        self.revisar()
        self.assertEqual(AlertaEmpresa.objects.filter(tipo='turno_sin_iniciar').count(), 1)
        AlertaEmpresa.objects.update(estado='Vista')
        self.revisar()
        alerta = AlertaEmpresa.objects.get(tipo='turno_sin_iniciar')
        self.assertEqual((alerta.estado, alerta.vigente), ('Vista', True))

    def test_avisos_que_ya_pasaron_y_quedaron_abiertos_se_cierran(self):
        # Versiones anteriores dejaban avisos no vigentes en «Vista» o «Nueva»: no se cerraban nunca
        hace = self.ahora - timedelta(hours=2)
        vista = AlertaEmpresa.objects.create(empresa=self.empresa, tipo='alerta_en_proceso', clave='alerta_en_proceso:1',
                                             descripcion='x', estado='Vista', vigente=False, normalizada=hace)
        nueva = AlertaEmpresa.objects.create(empresa=self.empresa, tipo='mensaje_sin_leer', clave='mensaje_sin_leer:1',
                                             descripcion='x', estado='Nueva', vigente=False)
        otra = AlertaEmpresa.objects.create(empresa=self.otra, tipo='hueco', clave='hueco:ruta:1', descripcion='x',
                                            estado='Vista', vigente=False)
        self.revisar()
        vista.refresh_from_db(), nueva.refresh_from_db(), otra.refresh_from_db()
        self.assertEqual((vista.estado, vista.resuelta), ('Resuelta', hace))
        self.assertEqual(nueva.estado, 'Resuelta')
        self.assertIsNotNone(nueva.resuelta)
        self.assertEqual(otra.estado, 'Vista')   # cada empresa revisa solo las suyas

    def test_si_vuelve_a_pasar_sale_otra(self):
        self.turno(30)
        for s in (110, 80, 50, 20, 5):
            self.punto(6.21, s, lon=-75.575)
        self.revisar()
        self.punto(6.21, 0)
        self.revisar()
        self.ahora += timedelta(minutes=5)
        for s in (110, 80, 50, 20, 5):
            self.punto(6.21, s, lon=-75.575)
        self.revisar()
        self.assertEqual(AlertaEmpresa.objects.filter(tipo='fuera_ruta').count(), 2)

    # ---------- Página y API ----------
    def test_api_lista_y_marcar_vista(self):
        self.turno(15)
        self.client.force_login(self.admin)
        datos = self.client.get('/api/alertas-empresa/').json()
        self.assertEqual(datos['nuevas'], 1)
        alerta = datos['alertas'][0]
        self.assertTrue(alerta['critica'])

        r = self.client.post(f'/api/alertas-empresa/{alerta["id"]}/estado/', {'estado': 'Vista'})
        self.assertEqual(r.json()['nuevas'], 0)
        self.assertEqual(AlertaEmpresa.objects.get(pk=alerta['id']).estado, 'Vista')

    def test_no_se_resuelven_a_mano(self):
        self.turno(15)
        self.revisar()
        alerta = AlertaEmpresa.objects.get()
        self.client.force_login(self.admin)
        for estado in ('Resuelta', 'Nueva'):
            r = self.client.post(f'/api/alertas-empresa/{alerta.pk}/estado/', {'estado': estado})
            self.assertEqual(r.status_code, 400)
        alerta.refresh_from_db()
        self.assertEqual((alerta.estado, alerta.vigente), ('Nueva', True))

    def test_api_dice_que_se_puede_hacer_desde_el_aviso(self):
        self.turno(15)
        reporte = self.reporte(15)
        self.client.force_login(self.admin)
        avisos = {a['tipo']: a for a in self.client.get('/api/alertas-empresa/').json()['alertas']}
        conductor = avisos['turno_sin_iniciar']['conductores'][0]
        self.assertEqual((conductor['id'], conductor['placa']), (self.conductor.pk, 'AAA111'))
        self.assertIn('telefono', conductor)                           # para el botón «Llamar»
        self.assertTrue(avisos['turno_sin_iniciar']['mapa'])          # la ruta tiene trazado
        self.assertEqual(avisos['alerta_sin_revisar']['alerta'], reporte.pk)
        self.assertEqual(avisos['alerta_sin_revisar']['conductores'], [])

    def test_mapa_del_aviso_trae_la_ruta_y_los_buses(self):
        self.turno(30)
        self.turno(30, bus=self.bus2, conductor=self.conductor2)
        self.andando(60, 0, lat=6.205)
        self.andando(60, 0, bus=self.bus2, lat=6.2058)
        self.revisar()
        aviso = AlertaEmpresa.objects.get(tipo='amontonados')
        self.client.force_login(self.admin)
        datos = self.client.get(f'/api/alertas-empresa/{aviso.pk}/mapa/').json()
        self.assertEqual(datos['ruta']['codigo'], 'C1')
        self.assertEqual(datos['ruta']['linea'][0], [6.2, -75.57])   # [lat, lng] para Leaflet
        self.assertEqual({b['placa'] for b in datos['buses']}, {'AAA111', 'BBB222'})
        self.assertEqual(datos['sin_ubicacion'], [])
        self.assertEqual(datos['punto']['texto'], 'Dónde se detectó')

        # Desde el aviso se le puede escribir a los dos conductores
        datos = self.client.get('/api/alertas-empresa/').json()
        conductores = next(a for a in datos['alertas'] if a['tipo'] == 'amontonados')['conductores']
        self.assertEqual([c['placa'] for c in conductores], ['AAA111', 'BBB222'])

        self.client.force_login(self.admin_otra)
        self.assertEqual(self.client.get(f'/api/alertas-empresa/{aviso.pk}/mapa/').status_code, 404)

    def test_mapa_de_ruta_sin_buses_trae_los_buses_de_turno(self):
        self.turno(15)
        self.turno(15, bus=self.bus2, conductor=self.conductor2)
        aviso = self.revisar()['ruta_sin_buses']
        self.client.force_login(self.admin)
        datos = self.client.get(f'/api/alertas-empresa/{aviso.pk}/mapa/').json()
        self.assertEqual(datos['sin_ubicacion'], ['AAA111', 'BBB222'])

    def test_chat_trae_los_ultimos_y_los_deja_leidos(self):
        for i in range(35):
            Mensaje.objects.create(conductor=self.conductor, de_empresa=bool(i % 2), texto=f'm{i}')
        self.client.force_login(self.admin)
        datos = self.client.get(f'/api/alertas-empresa/chat/{self.conductor.pk}/').json()
        self.assertEqual(len(datos['mensajes']), 30)
        self.assertEqual(datos['mensajes'][-1]['texto'], 'm34')       # los más nuevos, en orden
        self.assertTrue(datos['hay_mas'])
        self.assertFalse(Mensaje.objects.filter(de_empresa=False, leido__isnull=True).exists())

        self.client.force_login(self.admin_otra)
        self.assertEqual(self.client.get(f'/api/alertas-empresa/chat/{self.conductor.pk}/').status_code, 404)

    def test_al_leer_el_chat_el_aviso_se_cierra_sin_esperar(self):
        m = Mensaje.objects.create(conductor=self.conductor, de_empresa=False, texto='Llanta pinchada')
        Mensaje.objects.filter(pk=m.pk).update(creado=self.ahora - timedelta(minutes=12))
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get('/api/alertas-empresa/').json()['nuevas'], 1)
        self.client.get(f'/api/alertas-empresa/chat/{self.conductor.pk}/')
        # Sin ?ahora=1 esperaría la próxima revisión (30 s); con él, se cierra ya
        self.assertEqual(self.client.get('/api/alertas-empresa/').json()['nuevas'], 1)
        self.assertEqual(self.client.get('/api/alertas-empresa/?ahora=1').json()['nuevas'], 0)

    def test_publicar_desde_el_aviso_lo_cierra(self):
        # El atajo «Publicar en el mapa» envía lo mismo que el detalle: /estadoAlerta/<id>/ con estado=En_proceso
        reporte = self.reporte(15)
        aviso = self.revisar()['alerta_sin_revisar']
        self.client.force_login(self.admin)
        r = self.client.post(f'/estadoAlerta/{reporte.pk}/', {'estado': 'En_proceso'})
        self.assertRedirects(r, '/alertas/', fetch_redirect_response=False)
        reporte.refresh_from_db()
        self.assertEqual(reporte.estado, 'En_proceso')
        self.revisar()
        aviso.refresh_from_db()
        self.assertEqual(aviso.estado, 'Resuelta')

    def test_responder_desde_el_chat_del_aviso(self):
        self.client.force_login(self.admin)
        r = self.client.post(f'/mensajes/{self.conductor.pk}/enviar/', {'texto': '¿Qué pasó con la ruta?'},
                             HTTP_X_REQUESTED_WITH='fetch')
        self.assertEqual(r.json()['mensaje']['texto'], '¿Qué pasó con la ruta?')
        self.assertTrue(Mensaje.objects.filter(conductor=self.conductor, de_empresa=True).exists())

    def test_otra_empresa_no_la_ve_ni_la_cambia(self):
        self.turno(15)
        self.revisar()
        alerta = AlertaEmpresa.objects.get()
        self.client.force_login(self.admin_otra)
        self.assertEqual(self.client.get('/api/alertas-empresa/').json()['alertas'], [])
        r = self.client.post(f'/api/alertas-empresa/{alerta.pk}/estado/', {'estado': 'Vista'})
        self.assertEqual(r.status_code, 404)

    def test_comando_sin_alertas_de_pasajeros_no_crea_esos_ejemplos(self):
        salida = StringIO()
        call_command('alertas_empresa_ejemplo', empresa=self.empresa.pk, stdout=salida)
        tipos = set(AlertaEmpresa.objects.values_list('tipo', flat=True))
        self.assertNotIn('alerta_sin_revisar', tipos)
        self.assertNotIn('alerta_en_proceso', tipos)
        self.assertIn('ninguna alerta pendiente', salida.getvalue())

    def test_ver_una_alerta_vieja_desde_el_aviso(self):
        vieja = Alerta.objects.create(empresa=self.empresa, ruta=self.ruta, tipo='warning', descripcion='Ya pasó',
                                      estado='Resuelta')
        Alerta.objects.filter(pk=vieja.pk).update(fecha_creacion=self.ahora - timedelta(days=60))
        self.client.force_login(self.admin)
        marca = f'data-id="{vieja.pk}"'
        self.assertNotContains(self.client.get('/alertas/'), marca)                 # fuera de los 7 días
        self.assertContains(self.client.get(f'/alertas/?ver={vieja.pk}'), marca)   # pedida desde el aviso
        self.client.force_login(self.admin_otra)
        self.assertNotContains(self.client.get(f'/alertas/?ver={vieja.pk}'), marca)

    def test_pasajero_no_entra(self):
        self.assertEqual(self.client.get('/api/alertas-empresa/').status_code, 403)

    def test_pagina_y_menu_muestran_las_nuevas(self):
        self.turno(15)
        self.client.force_login(self.admin)
        r = self.client.get('/alertas/')
        self.assertContains(r, 'De la empresa')
        self.assertContains(r, 'id="navAlertasEmpresa"')
        self.assertContains(r, 'alertas_empresa.js')

    def test_comando_de_ejemplo(self):
        pendiente = self.reporte(5)
        publicada = Alerta.objects.create(empresa=self.empresa, ruta=self.ruta, tipo='warning', descripcion='Obra',
                                          estado='En_proceso')
        call_command('alertas_empresa_ejemplo', empresa=self.empresa.pk, stdout=StringIO())
        call_command('alertas_empresa_ejemplo', empresa=self.empresa.pk, stdout=StringIO())
        self.assertEqual(AlertaEmpresa.objects.filter(empresa=self.empresa).count(), len(AlertaEmpresa.TIPOS))
        avisos = {a.tipo: a for a in AlertaEmpresa.objects.all()}
        self.assertEqual(avisos['alerta_sin_revisar'].alerta, pendiente)    # una alerta en el estado del aviso
        self.assertEqual(avisos['alerta_en_proceso'].alerta, publicada)
        self.revisar()   # la operación no las cierra
        self.assertEqual(AlertaEmpresa.objects.filter(vigente=True, clave__startswith='ejemplo:').count(),
                         len(AlertaEmpresa.TIPOS))

        # Se cierran como las reales al atender su alerta de pasajero o abrir el chat
        Alerta.objects.filter(pk=pendiente.pk).update(estado='En_proceso')
        Alerta.objects.filter(pk=publicada.pk).update(estado='Resuelta')
        self.revisar()
        self.client.force_login(self.admin)
        self.client.get(f'/api/alertas-empresa/chat/{avisos["mensaje_sin_leer"].conductor_id}/')
        cerradas = set(AlertaEmpresa.objects.filter(estado='Resuelta', vigente=False).values_list('tipo', flat=True))
        self.assertEqual(cerradas, {'alerta_sin_revisar', 'alerta_en_proceso', 'mensaje_sin_leer'})

        # Las demás, al día
        AlertaEmpresa.objects.update(creada=self.ahora - timedelta(hours=25))
        self.revisar()
        self.assertFalse(AlertaEmpresa.objects.exclude(estado='Resuelta').exists())
        # Si se vuelve a correr, salen de nuevo
        call_command('alertas_empresa_ejemplo', empresa=self.empresa.pk, stdout=StringIO())
        # (ya no hay ninguna pendiente: la de «sin revisar» no sale; la que se publicó sirve para «en proceso»)
        self.assertEqual(AlertaEmpresa.objects.filter(vigente=True).count(), len(AlertaEmpresa.TIPOS) - 1)
        call_command('alertas_empresa_ejemplo', empresa=self.empresa.pk, borrar=True, stdout=StringIO())
        self.assertFalse(AlertaEmpresa.objects.exists())
