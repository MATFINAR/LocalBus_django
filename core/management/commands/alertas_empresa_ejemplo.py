"""Crea una alerta de la empresa de cada tipo, de ejemplo, para ver cómo se ven en la pestaña «De la empresa».

    python manage.py alertas_empresa_ejemplo --empresa 1
    python manage.py alertas_empresa_ejemplo --empresa 1 --borrar

Usan buses, rutas, conductores y alertas reales de la empresa, pero el texto empieza por «Ejemplo:» y la clave por
«ejemplo:», así la revisión automática no las cierra por la operación. Se cierran al día, o antes si se atiende
su alerta de pasajero (se publica, resuelve o descarta) o se abre el chat del mensaje. Si se vuelve a correr, no se
repiten.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import Alerta, AlertaEmpresa, Empresa

PREFIJO = 'ejemplo:'


class Command(BaseCommand):
    help = 'Crea (o borra con --borrar) una alerta de la empresa de cada tipo, de ejemplo.'

    def add_arguments(self, parser):
        parser.add_argument('--empresa', type=int, required=True, help='id de la empresa')
        parser.add_argument('--borrar', action='store_true', help='borra las de ejemplo en vez de crearlas')

    def handle(self, *args, **opciones):
        empresa = Empresa.objects.filter(pk=opciones['empresa']).first()
        if empresa is None:
            raise CommandError(f'No existe la empresa {opciones["empresa"]}.')
        ejemplos = AlertaEmpresa.objects.filter(empresa=empresa, clave__startswith=PREFIJO)
        if opciones['borrar']:
            total = ejemplos.count()
            ejemplos.delete()
            self.stdout.write(self.style.SUCCESS(f'Se borraron {total} alertas de ejemplo de {empresa.nombre}.'))
            return

        ruta = empresa.rutas.filter(habilitado=True).order_by('codigo').first()
        buses = list(empresa.buses.filter(habilitado=True).order_by('placa')[:2])
        conductor = empresa.conductores.filter(habilitado=True).order_by('nombre').first()
        if not (ruta and buses and conductor):
            raise CommandError('La empresa necesita al menos una ruta, un bus y un conductor habilitados.')
        bus = buses[0]
        otro = buses[1] if len(buses) > 1 else buses[0]
        # Cada aviso de alertas de pasajeros usa una alerta en el estado del que habla, para que al atenderla (publicarla
        # o resolverla) el aviso se cierre como uno real. Si no hay ninguna en ese estado, ese ejemplo no se crea.
        principales = Alerta.objects.filter(ruta__empresa=empresa, alerta_principal__isnull=True).select_related('ruta')
        de_pasajeros = {
            'alerta_sin_revisar': principales.filter(estado='Pendiente').order_by('-fecha_creacion').first(),
            'alerta_en_proceso': principales.filter(estado='En_proceso').order_by('-fecha_creacion').first(),
        }
        punto = ruta.punto_origen
        lat, lng = (punto.y + 0.004, punto.x + 0.003) if punto else (None, None)
        quien = f'El bus {bus.placa} ({conductor.nombre}, ruta {ruta.codigo})'

        def texto(alerta):
            return f'«{alerta.descripcion[:80]}» (ruta {alerta.ruta.codigo})' if alerta else ''

        datos = [
            ('fuera_ruta', f'{quien} lleva más de 2 min fuera del recorrido. Ahora está a 450 m de la ruta.', True),
            ('detenido', f'{quien} lleva más de 10 min detenido en el recorrido, lejos del inicio y del retorno.', True),
            ('sin_senal', f'{quien} no envía su ubicación hace 7 min, en pleno turno.', True),
            ('turno_sin_iniciar', f'{conductor.nombre} debía empezar hace 15 min con el bus {bus.placa} en la ruta '
                                  f'{ruta.codigo}, y el bus aún no envía su ubicación.', False),
            ('retraso', f'{quien} no pasa por el inicio hace 1 h 40 min; una vuelta completa toma unos 70 min.', True),
            ('amontonados', f'Los buses {bus.placa} y {otro.placa} de la ruta {ruta.codigo} van a 180 m uno del otro, '
                            f'en el mismo sentido.', True),
            ('hueco', f'De la ruta {ruta.codigo} no sale ningún bus del inicio hace 45 min; hoy debería salir uno '
                      f'cada 20 min.', False),
            ('ruta_sin_buses', f'La ruta {ruta.codigo} · {ruta.nombre} tiene 2 turnos en curso, pero ningún bus está '
                               f'enviando su ubicación.', False),
            ('muchos_reportes', f'4 reportes de pasajeros en la ruta {ruta.codigo} · {ruta.nombre} en la última hora.',
             False),
            ('mensaje_sin_leer', f'{conductor.nombre} tiene 2 mensajes sin leer; el primero hace 25 min.', False),
            ('alerta_sin_revisar', f'{texto(de_pasajeros["alerta_sin_revisar"])} lleva 35 min pendiente: publícala, '
                                   f'resuélvela o descártala.', False),
            ('alerta_en_proceso', f'{texto(de_pasajeros["alerta_en_proceso"])} lleva 2 días en proceso. Revisa si ya '
                                  f'se resolvió.', False),
        ]
        omitidas = [t for t, a in de_pasajeros.items() if a is None]
        datos = [d for d in datos if d[0] not in omitidas]
        creadas = 0
        with transaction.atomic():
            for tipo, descripcion, con_punto in datos:
                _, nueva = AlertaEmpresa.objects.get_or_create(
                    empresa=empresa, clave=f'{PREFIJO}{tipo}', vigente=True,
                    defaults={
                        'tipo': tipo, 'descripcion': f'Ejemplo: {descripcion}'[:300],
                        'ruta': ruta if tipo != 'mensaje_sin_leer' else None,
                        'bus': bus if tipo in AlertaEmpresa.CRITICAS | {'retraso', 'amontonados'} else None,
                        'conductor': conductor if tipo in AlertaEmpresa.CRITICAS | {'retraso', 'mensaje_sin_leer'}
                        else None,
                        'alerta': de_pasajeros.get(tipo),
                        'latitud': lat if con_punto else None, 'longitud': lng if con_punto else None,
                    })
                creadas += nueva
        self.stdout.write(self.style.SUCCESS(
            f'{empresa.nombre}: {creadas} alertas de ejemplo creadas ({len(datos) - creadas} ya existían).'))
        estados = {'alerta_sin_revisar': 'pendiente', 'alerta_en_proceso': 'en proceso'}
        for tipo in omitidas:
            self.stdout.write(f'No se creó «{dict(AlertaEmpresa.TIPOS)[tipo]}»: la empresa no tiene ninguna alerta '
                              f'{estados[tipo]}.')
