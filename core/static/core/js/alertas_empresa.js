// ============================================================
// ALERTAS_EMPRESA.JS - Pestaña «De la empresa» del centro de alertas: situaciones de la operación que solo ve la
// empresa (bus fuera de ruta, sin señal, turno sin iniciar...). Las detecta el servidor (core/alertas_empresa.py);
// aquí se muestran, se actualizan cada 30 s y se atienden sin salir de la pestaña: el detalle de la alerta, el chat
// con el conductor y el mapa se abren en ventanas encima. La pestaña se recuerda al recargar.
// Diseño según docs/GUIA_DE_DISENO.md: sin alert() ni confirm() ni emojis.
// ============================================================
document.addEventListener('DOMContentLoaded', function () {
    'use strict';

    const seccion = document.getElementById('alertasEmpresa');
    if (!seccion) return;

    // Ventanas y detalle de alertas.js (se carga antes)
    const ventanas = window.LocalBusAlertas;
    const raiz = document.getElementById('alertas');
    const lista = document.getElementById('aeLista');
    const estado = document.getElementById('aeEstado');
    const vacio = document.getElementById('aeVacio');
    const vacioTitulo = document.getElementById('aeVacioTitulo');
    const vacioTexto = document.getElementById('aeVacioTexto');
    const btnTodasVistas = document.getElementById('aeTodasVistas');
    const cuentaPestana = document.getElementById('aeCuentaPestana');
    const csrf = seccion.querySelector('[name=csrfmiddlewaretoken]').value;
    const CADA = 30000;
    const PALETA_RUTAS = ['#087F8C', '#6B3FA0', '#B85C00', '#A82A7B', '#5C6B1E', '#7A4A2B', '#3F5B7A'];
    const VACIOS = {
        abiertas: ['Todo en orden', 'No hay situaciones abiertas en tu operación.'],
        criticas: ['Sin alertas críticas', 'Ningún bus está fuera de ruta, detenido o sin señal, y todos los turnos arrancaron.'],
        resueltas: ['Nada resuelto hoy', 'Cuando se arregla lo que causó un aviso, se cierra solo y se queda aquí 24 horas.'],
    };
    // Los avisos no se resuelven a mano: se cierran solos cuando pasa esto (abierto: qué falta; resuelto: qué pasó)
    const CIERRE = {
        fuera_ruta: ['cuando el bus vuelva al recorrido', 'el bus volvió al recorrido o terminó su turno'],
        detenido: ['cuando el bus vuelva a moverse', 'el bus volvió a moverse o terminó su turno'],
        sin_senal: ['cuando el bus vuelva a enviar su ubicación', 'el bus volvió a enviar su ubicación o terminó su turno'],
        turno_sin_iniciar: ['cuando el bus empiece a enviar su ubicación', 'el bus empezó a enviar su ubicación o terminó el turno'],
        retraso: ['cuando el bus pase por el inicio de la ruta', 'el bus pasó por el inicio o terminó su turno'],
        amontonados: ['cuando los buses se separen', 'los buses se separaron'],
        hueco: ['cuando salga un bus del inicio de la ruta', 'salió un bus del inicio o terminaron los turnos'],
        ruta_sin_buses: ['cuando algún bus de la ruta envíe su ubicación', 'un bus de la ruta envió su ubicación o terminaron los turnos'],
        muchos_reportes: ['cuando bajen los reportes de la última hora', 'bajaron los reportes de la última hora'],
        mensaje_sin_leer: ['al abrir el chat', 'se leyeron los mensajes'],
        alerta_sin_revisar: ['al publicar, resolver o descartar la alerta', 'la alerta ya se revisó'],
        alerta_en_proceso: ['al marcar la alerta resuelta', 'la alerta ya se resolvió'],
    };

    let alertas = [];
    let filtro = 'abiertas';
    let activa = false;
    let temporizador = null;

    function colorRuta(id) {
        return PALETA_RUTAS[Number(id) % PALETA_RUTAS.length];
    }

    // Un aviso que debe verse aunque la lista termine de cargar después (si no, lo taparía «Revisado a las...»)
    let avisoPendiente = '';

    function avisar(texto) {
        estado.textContent = texto;
    }

    // ---------- Pestaña: mostrarla y recordarla ----------
    // alertas.js cambia la pestaña y esconde la lista de las rutas; aquí se esconde lo demás de esa vista
    // La primera carga revisa sin esperar los 30 s: si se acaba de publicar o resolver una alerta (la página se
    // recargó), su aviso ya sale cerrado
    let primera = true;

    function mostrar(si) {
        activa = si;
        seccion.hidden = !si;
        raiz.classList.toggle('alertas--empresa', si);
        if (si) cargar(primera);
        if (si) primera = false;
        programar();
    }

    // Al recargar (o al volver de publicar, resolver o descartar una alerta) se sigue en la misma pestaña
    function recordar(vista) {
        try { sessionStorage.setItem('alertas.vista', vista); } catch (e) { /* sin almacenamiento: no se recuerda */ }
        const url = new URL(window.location.href);
        if (vista === 'empresa') url.searchParams.set('vista', 'empresa');
        else url.searchParams.delete('vista');
        history.replaceState(null, '', url.pathname + url.search);
    }

    function recordada() {
        try { return sessionStorage.getItem('alertas.vista'); } catch (e) { return null; }
    }

    document.querySelectorAll('.al-pestanas--vista .al-pestana').forEach(function (p) {
        p.addEventListener('click', function () {
            mostrar(p.dataset.vista === 'empresa');
            recordar(p.dataset.vista);
        });
    });

    // ---------- Datos ----------
    // ahora: revisa sin esperar los 30 s (después de atender algo aquí mismo)
    function cargar(ahora) {
        return fetch('/api/alertas-empresa/' + (ahora ? '?ahora=1' : ''), { headers: { 'Accept': 'application/json' } })
            .then(function (r) {
                if (!r.ok) throw new Error();
                return r.json();
            })
            .then(function (datos) {
                alertas = datos.alertas;
                ponerCuenta(datos.nuevas);
                pintar();
                // «3:05 p. m.» ya termina en punto
                if (avisoPendiente) {
                    avisar(avisoPendiente);
                    avisoPendiente = '';
                    return;
                }
                avisar('Revisado a las ' + new Date().toLocaleTimeString('es-CO', { hour: 'numeric', minute: '2-digit' }).replace(/\.?$/, '.'));
            })
            .catch(function () {
                avisar('No pudimos revisar la operación. Lo intentaremos de nuevo en unos segundos.');
            });
    }

    // Sigue revisando cada 30 s mientras la pestaña está a la vista (y la ventana no está en segundo plano)
    function programar() {
        clearTimeout(temporizador);
        if (!activa) return;
        temporizador = setTimeout(function () {
            if (document.hidden) return programar();
            cargar().then(programar);
        }, CADA);
    }

    document.addEventListener('visibilitychange', function () {
        if (activa && !document.hidden) cargar();
    });

    function ponerCuenta(nuevas) {
        cuentaPestana.firstChild.textContent = String(nuevas);
        cuentaPestana.classList.toggle('al-cuenta--critica', nuevas > 0);
        const nav = document.getElementById('navAlertasEmpresa');
        if (nav) {
            nav.firstChild.textContent = String(nuevas);
            nav.hidden = !nuevas;
        }
    }

    function enFiltro(a) {
        if (filtro === 'resueltas') return a.estado === 'Resuelta';
        if (a.estado === 'Resuelta') return false;
        return filtro === 'abiertas' || a.critica;
    }

    // ---------- Pintar ----------
    function tiempoRelativo(iso) {
        const min = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 60000));
        if (min < 1) return 'hace unos segundos';
        if (min < 60) return 'hace ' + min + ' min';
        const h = Math.floor(min / 60);
        return h < 24 ? 'hace ' + h + ' h' : 'hace ' + Math.floor(h / 24) + (h < 48 ? ' día' : ' días');
    }

    function horaLarga(iso) {
        return new Date(iso).toLocaleString('es-CO', { day: '2-digit', month: '2-digit', year: 'numeric', hour: 'numeric', minute: '2-digit' });
    }

    function el(etiqueta, clase, texto) {
        const nodo = document.createElement(etiqueta);
        if (clase) nodo.className = clase;
        if (texto !== undefined) nodo.textContent = texto;
        return nodo;
    }

    function boton(texto, clase, alPulsar) {
        const b = el('button', 'al-boton ae-boton ' + clase, texto);
        b.type = 'button';
        b.addEventListener('click', alPulsar);
        return b;
    }

    function cargando(b, texto) {
        b.disabled = true;
        b.textContent = texto;
    }

    function fila(a) {
        const item = el('li', 'ae-item' + (a.critica ? ' ae-item--critica' : ' ae-item--importante')
            + (a.estado === 'Resuelta' ? ' ae-item--resuelta' : '') + (a.estado === 'Nueva' ? ' ae-item--nueva' : ''));

        const tope = el('div', 'ae-tope');
        tope.appendChild(el('span', 'ae-tipo', a.tipo_texto));
        if (a.critica && a.estado !== 'Resuelta') tope.appendChild(el('span', 'ae-gravedad', 'Crítica'));
        const hora = el('time', 'al-hora', tiempoRelativo(a.creada));
        hora.dateTime = a.creada;
        hora.title = horaLarga(a.creada);
        tope.appendChild(hora);
        item.appendChild(tope);

        item.appendChild(el('p', 'ae-descripcion', a.descripcion));

        const datos = el('p', 'ae-datos');
        if (a.ruta) {
            const placa = el('span', 'al-placa al-placa--mini', a.ruta.codigo);
            placa.style.background = colorRuta(a.ruta.id);
            placa.title = a.ruta.nombre;
            datos.appendChild(placa);
        }
        if (a.bus) datos.appendChild(el('span', '', 'Bus ' + a.bus));
        if (a.conductor) datos.appendChild(el('span', '', a.conductor));
        if (datos.childNodes.length) item.appendChild(datos);

        const cierre = CIERRE[a.tipo];
        if (a.estado === 'Resuelta') {
            item.appendChild(el('p', 'ae-nota ae-nota--ok', 'Resuelta ' + tiempoRelativo(a.resuelta) + (cierre ? ': ' + cierre[1] : '') + '.'));
        } else {
            if (cierre) item.appendChild(el('p', 'ae-nota', 'Se cierra sola ' + cierre[0] + '.'));
            const atender = acciones(a);
            if (atender.childNodes.length) item.appendChild(atender);
        }

        // El aviso en sí: solo se marca visto (se resuelve solo)
        const pie = el('div', 'ae-pie');
        pie.appendChild(el('span', 'al-estado ae-estado-' + a.estado.toLowerCase(), a.estado));
        if (a.estado === 'Nueva') pie.appendChild(boton('Marcar vista', 'al-boton--secundario', function () { cambiar([a.id], 'Vista', this); }));
        item.appendChild(pie);
        return item;
    }

    // Botones para atender cada tipo de aviso, el principal primero. Todo se abre encima de esta pestaña
    function acciones(a) {
        const caja = el('div', 'ae-acciones');
        const sec = 'al-boton--secundario';
        const uno = a.conductores[0];
        function mapa(principal) {
            if (a.mapa) caja.appendChild(boton('Ver en el mapa', principal ? '' : sec, function () { abrirMapa(a); }));
        }
        function escribir(c, texto, principal) {
            caja.appendChild(boton(texto, principal ? '' : sec, function () { abrirChat(a, c); }));
        }

        switch (a.tipo) {
        case 'alerta_sin_revisar':
            caja.appendChild(boton('Publicar en el mapa', '', function () { estadoAlerta(a.alerta, 'En_proceso', this, 'Publicando…'); }));
            caja.appendChild(boton('Ver la alerta', sec, function () { verAlerta(a.alerta); }));
            mapa();
            break;
        case 'alerta_en_proceso':
            caja.appendChild(boton('Marcar la alerta resuelta', 'al-boton--exito', function () { estadoAlerta(a.alerta, 'Resuelta', this, 'Guardando…'); }));
            caja.appendChild(boton('Ver la alerta', sec, function () { verAlerta(a.alerta); }));
            break;
        case 'mensaje_sin_leer':
            if (uno) {
                escribir(uno, 'Abrir el chat', true);
                llamar(caja, uno);
            }
            break;
        case 'sin_senal':
        case 'turno_sin_iniciar':
            // Su app no está enviando nada: lo primero es llamarlo
            if (uno) {
                llamar(caja, uno, true);
                escribir(uno, 'Escribir al conductor', !uno.telefono);
            }
            mapa();
            break;
        case 'fuera_ruta':
        case 'detenido':
        case 'retraso':
            if (uno) {
                escribir(uno, 'Escribir al conductor', true);
                llamar(caja, uno);
            }
            mapa();
            break;
        case 'amontonados':
            mapa(true);
            a.conductores.forEach(function (c) { escribir(c, 'Escribir a ' + c.nombre + ' (' + c.placa + ')'); });
            break;
        case 'muchos_reportes':
            if (a.ruta) caja.appendChild(boton('Ver los reportes', '', function () { verReportes(a.ruta); }));
            mapa();
            break;
        default:  // hueco, ruta_sin_buses: dónde están los buses de la ruta
            mapa(true);
        }
        // Usar cualquiera de estos botones es atender el aviso: deja de ser nuevo
        if (a.estado === 'Nueva') {
            caja.addEventListener('click', function (e) {
                if (e.target.closest('button, a')) vistoAlAtender(a);
            });
        }
        return caja;
    }

    function llamar(caja, c, principal) {
        if (!c.telefono) return;
        const a = el('a', 'al-boton ae-boton' + (principal ? '' : ' al-boton--secundario'), 'Llamar · ' + c.telefono);
        a.href = 'tel:' + c.telefono.replace(/[^\d+]/g, '');
        a.setAttribute('aria-label', 'Llamar a ' + c.nombre + ' al ' + c.telefono);
        caja.appendChild(a);
    }

    function pintar() {
        const cuentas = { abiertas: 0, criticas: 0, resueltas: 0 };
        alertas.forEach(function (a) {
            if (a.estado === 'Resuelta') cuentas.resueltas++;
            else {
                cuentas.abiertas++;
                if (a.critica) cuentas.criticas++;
            }
        });
        Object.keys(cuentas).forEach(function (k) {
            const c = seccion.querySelector('[data-ae-cuenta="' + k + '"]');
            c.textContent = cuentas[k];
            c.classList.toggle('al-cuenta--critica', k === 'criticas' && cuentas[k] > 0);
        });

        const visibles = alertas.filter(enFiltro);
        lista.textContent = '';
        visibles.forEach(function (a) { lista.appendChild(fila(a)); });
        vacio.hidden = visibles.length > 0;
        vacioTitulo.textContent = VACIOS[filtro][0];
        vacioTexto.textContent = VACIOS[filtro][1];
        btnTodasVistas.hidden = filtro === 'resueltas' || !visibles.some(function (a) { return a.estado === 'Nueva'; });
    }

    seccion.querySelectorAll('[data-ae-filtro]').forEach(function (p) {
        p.addEventListener('click', function () {
            filtro = p.dataset.aeFiltro;
            seccion.querySelectorAll('[data-ae-filtro]').forEach(function (o) {
                o.classList.toggle('activa', o === p);
                o.setAttribute('aria-pressed', o === p ? 'true' : 'false');
            });
            pintar();
        });
    });

    // ---------- El aviso: marcarlo visto (se resuelve solo) ----------
    function cambiar(ids, nuevo, origen) {
        if (origen) origen.disabled = true;
        const datos = new FormData();
        datos.append('csrfmiddlewaretoken', csrf);
        datos.append('estado', nuevo);
        datos.append('ids', ids.join(','));
        fetch('/api/alertas-empresa/0/estado/', { method: 'POST', body: datos })
            .then(function (r) { return r.json().then(function (d) { if (!r.ok) throw new Error(d.error); return d; }); })
            .then(function () { return cargar(); })
            .catch(function (e) {
                if (origen) origen.disabled = false;
                avisar((e && e.message) || 'No pudimos guardar el cambio. Revisa tu conexión.');
            });
    }

    // Al pulsar un botón para atender el aviso. keepalive: llega aunque el botón recargue la página (publicar,
    // resolver o abrir una alerta que no está en la lista)
    function vistoAlAtender(a) {
        if (a.estado !== 'Nueva') return;
        a.estado = 'Vista';
        const datos = new FormData();
        datos.append('csrfmiddlewaretoken', csrf);
        datos.append('estado', 'Vista');
        fetch('/api/alertas-empresa/' + a.id + '/estado/', { method: 'POST', body: datos, keepalive: true })
            .then(function (r) { if (r.ok) return cargar(); })
            .catch(function () { a.estado = 'Nueva'; });
    }

    btnTodasVistas.addEventListener('click', function () {
        const nuevas = alertas.filter(function (a) { return a.estado === 'Nueva' && enFiltro(a); })
            .map(function (a) { return a.id; });
        if (nuevas.length) cambiar(nuevas, 'Vista', btnTodasVistas);
    });

    // ---------- Alertas de pasajeros: detalle y atajos ----------
    // El detalle de alertas.js, encima de esta pestaña. Lo que se haga ahí recarga la página y se vuelve aquí.
    // Si la alerta no está en la lista (es más vieja que el periodo elegido), se recarga la página con ella (?ver=)
    function verAlerta(id) {
        if (ventanas && ventanas.abrirDetalle(id)) return;
        recordar('empresa');
        window.location.href = '/alertas/?vista=empresa&ver=' + encodeURIComponent(id);
    }

    // Muchos reportes: los de esa ruta en «De las rutas» (la misma página, con el filtro de ruta puesto)
    function verReportes(ruta) {
        const filtroRuta = document.getElementById('filtroRuta');
        const opcion = filtroRuta && filtroRuta.querySelector('option[value="' + ruta.id + '"]');
        if (!opcion) {
            avisar('La ruta ' + ruta.codigo + ' no tiene reportes en la lista de «De las rutas». Puede que ya los hayan resuelto o descartado.');
            return;
        }
        document.querySelector('.al-pestanas--vista .al-pestana[data-vista="publicas"]').click();
        filtroRuta.value = String(ruta.id);
        filtroRuta.dispatchEvent(new Event('change'));
        const grilla = document.getElementById('alertsGrid');
        if (grilla) grilla.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }

    // Publicar o resolver la alerta del pasajero (como en su detalle); al recargar se sigue en esta pestaña
    function estadoAlerta(id, nuevo, origen, texto) {
        if (!ventanas) return verAlerta(id);
        cargando(origen, texto);
        recordar('empresa');
        ventanas.enviarPost('/estadoAlerta/' + id + '/', { estado: nuevo });
    }

    // ---------- Ventanas propias (chat y mapa) ----------
    function abrirVentana(modal, foco) {
        if (ventanas) ventanas.abrir(modal, foco);
        else { modal.hidden = false; modal.classList.add('abierto'); }
    }

    function cerrarVentana(modal) {
        if (ventanas) ventanas.cerrar(modal);
        else { modal.classList.remove('abierto'); modal.hidden = true; }
    }

    [document.getElementById('aeChatModal'), document.getElementById('aeMapaModal')].forEach(function (modal) {
        modal.addEventListener('mousedown', function (e) { if (e.target === modal) cerrarVentana(modal); });
        modal.querySelector('[data-ae-cerrar]').addEventListener('click', function () { cerrarVentana(modal); });
    });

    // Avisa cuando una ventana se cierra, sea con la X, con Escape (alertas.js) o con un clic afuera
    function alCerrar(modal, fn) {
        new MutationObserver(function () { if (modal.hidden) fn(); })
            .observe(modal, { attributes: true, attributeFilter: ['hidden'] });
    }

    // ---------- Chat con el conductor ----------
    const chatModal = document.getElementById('aeChatModal');
    const chatTitulo = document.getElementById('aeChatTitulo');
    const chatContexto = document.getElementById('aeChatContexto');
    const chatTelefono = document.getElementById('aeChatTelefono');
    const chatMas = document.getElementById('aeChatMas');
    const chatCompleto = document.getElementById('aeChatCompleto');
    const chatLista = document.getElementById('aeChatLista');
    const chatForm = document.getElementById('aeChatForm');
    const chatTexto = document.getElementById('aeChatTexto');
    const chatEnviar = document.getElementById('aeChatEnviar');
    const chatError = document.getElementById('aeChatError');
    const chat = { conductor: null, ultimo: 0, temporizador: null, peticion: 0 };

    function errorChat(texto) {
        chatError.textContent = texto || '';
        chatError.hidden = !texto;
    }

    function pintarMensaje(m) {
        if (m.id <= chat.ultimo) return;
        chat.ultimo = m.id;
        const li = el('li', 'ae-msj ' + (m.de_empresa ? 'ae-msj--empresa' : 'ae-msj--conductor'));
        if (m.grupo) li.appendChild(el('span', 'ae-msj-grupo', 'A ' + m.grupo));
        li.appendChild(el('p', 'ae-msj-texto', m.texto));
        const cuando = el('time', 'ae-msj-hora', (m.de_empresa ? 'Tu empresa' : chat.conductor.nombre) + ' · ' + m.fecha + ', ' + m.hora);
        cuando.dateTime = m.creado;
        li.appendChild(cuando);
        chatLista.appendChild(li);
    }

    function bajarChat() {
        chatLista.scrollTop = chatLista.scrollHeight;
    }

    // c: el conductor del aviso ({id, nombre, telefono, placa})
    function abrirChat(a, c) {
        const peticion = ++chat.peticion;
        chat.conductor = null;
        chat.ultimo = 0;
        chatLista.textContent = '';
        chatTitulo.textContent = 'Chat con ' + c.nombre;
        chatContexto.hidden = a.tipo === 'mensaje_sin_leer';
        chatContexto.textContent = 'Sobre el aviso: ' + a.descripcion;
        chatTelefono.hidden = true;
        chatMas.hidden = true;
        chatTexto.value = '';
        chatTexto.disabled = true;
        chatEnviar.disabled = true;
        errorChat('');
        chatLista.appendChild(el('li', 'ae-chat-cargando', 'Cargando la conversación…'));
        abrirVentana(chatModal, chatTexto);

        fetch('/api/alertas-empresa/chat/' + c.id + '/',{ headers: { 'Accept': 'application/json' } })
            .then(function (r) { return r.json().then(function (d) { if (!r.ok) throw new Error(d.error); return d; }); })
            .then(function (datos) {
                if (peticion !== chat.peticion) return;
                chat.conductor = datos.conductor;
                chatLista.textContent = '';
                if (!datos.mensajes.length) chatLista.appendChild(el('li', 'ae-chat-cargando', 'Todavía no se han escrito. Escríbele el primer mensaje.'));
                datos.mensajes.forEach(pintarMensaje);
                bajarChat();
                chatCompleto.href = '/mensajes/?c=' + datos.conductor.id;
                chatMas.hidden = !datos.hay_mas;
                if (datos.conductor.telefono) {
                    chatTelefono.textContent = 'Teléfono: ';
                    const tel = el('a', 'al-enlace', datos.conductor.telefono);
                    tel.href = 'tel:' + datos.conductor.telefono.replace(/[^\d+]/g, '');
                    chatTelefono.appendChild(tel);
                    chatTelefono.hidden = false;
                }
                const puede = datos.conductor.habilitado;
                chatTexto.disabled = !puede;
                chatEnviar.disabled = !puede;
                if (!puede) errorChat(datos.conductor.nombre + ' está inhabilitado: no puede recibir mensajes. Habilítalo en Conductores.');
                else chatTexto.focus();
                // Al abrirlo, sus mensajes quedaron leídos: el aviso de «mensaje sin leer» se cierra
                cargar(true);
                seguirChat(peticion);
            })
            .catch(function (e) {
                if (peticion !== chat.peticion) return;
                chatLista.textContent = '';
                errorChat((e && e.message) || 'No pudimos abrir la conversación. Revisa tu conexión.');
            });
    }

    // Mientras la ventana está abierta, trae lo que el conductor responda
    function seguirChat(peticion) {
        clearTimeout(chat.temporizador);
        chat.temporizador = setTimeout(function () {
            if (peticion !== chat.peticion || chatModal.hidden || !chat.conductor) return;
            fetch('/mensajes/' + chat.conductor.id + '/nuevos/?desde=' + chat.ultimo, { headers: { 'Accept': 'application/json' } })
                .then(function (r) { return r.ok ? r.json() : { mensajes: [] }; })
                .then(function (datos) {
                    if (peticion !== chat.peticion) return;
                    const habia = chat.ultimo;
                    datos.mensajes.forEach(pintarMensaje);
                    if (chat.ultimo !== habia) bajarChat();
                })
                .catch(function () { /* se reintenta en la siguiente vuelta */ })
                .then(function () { seguirChat(peticion); });
        }, 8000);
    }

    alCerrar(chatModal, function () {
        chat.peticion++;
        clearTimeout(chat.temporizador);
    });

    chatForm.addEventListener('submit', function (e) {
        e.preventDefault();
        const texto = chatTexto.value.trim();
        if (!chat.conductor || chatEnviar.disabled) return;
        if (!texto) {
            errorChat('Escribe el mensaje antes de enviarlo.');
            chatTexto.focus();
            return;
        }
        errorChat('');
        chatEnviar.disabled = true;
        chatEnviar.textContent = 'Enviando…';
        const datos = new FormData();
        datos.append('csrfmiddlewaretoken', csrf);
        datos.append('texto', texto);
        fetch('/mensajes/' + chat.conductor.id + '/enviar/', {
            method: 'POST', body: datos, headers: { 'X-Requested-With': 'fetch', 'Accept': 'application/json' },
        })
            .then(function (r) { return r.json().then(function (d) { if (!r.ok) throw new Error(d.error); return d; }); })
            .then(function (d) {
                const vacioChat = chatLista.querySelector('.ae-chat-cargando');
                if (vacioChat) vacioChat.remove();
                pintarMensaje(d.mensaje);
                bajarChat();
                chatTexto.value = '';
            })
            .catch(function (err) { errorChat((err && err.message) || 'No pudimos enviar el mensaje. Revisa tu conexión.'); })
            .then(function () {
                chatEnviar.disabled = false;
                chatEnviar.textContent = 'Enviar';
                chatTexto.focus();
            });
    });

    // Enter envía; Mayús + Enter hace un salto de línea
    chatTexto.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            chatForm.requestSubmit();
        }
    });

    // ---------- Mapa del aviso ----------
    const mapaModal = document.getElementById('aeMapaModal');
    const mapaTitulo = document.getElementById('aeMapaTitulo');
    const mapaTexto = document.getElementById('aeMapaTexto');
    const mapaCaja = document.getElementById('aeMapa');
    const mapaLeyenda = document.getElementById('aeMapaLeyenda');
    let mapa = null;
    let capas = null;
    let pedidoMapa = 0;

    function colorVar(nombre, otro) {
        return getComputedStyle(document.documentElement).getPropertyValue(nombre).trim() || otro;
    }

    function leyenda(color, texto, punteada) {
        const li = el('li', 'ae-leyenda');
        const muestra = el('span', 'ae-leyenda-muestra' + (punteada ? ' ae-leyenda-muestra--punteada' : ''));
        muestra.style.setProperty('--muestra', color);
        li.append(muestra, document.createTextNode(texto));
        mapaLeyenda.appendChild(li);
    }

    function abrirMapa(a) {
        const pedido = ++pedidoMapa;
        mapaTitulo.textContent = a.tipo_texto;
        mapaTexto.textContent = a.descripcion;
        mapaLeyenda.textContent = '';
        abrirVentana(mapaModal, mapaModal.querySelector('[data-ae-cerrar]'));
        if (typeof L === 'undefined') {
            mapaCaja.textContent = 'No se pudo cargar el mapa. Revisa tu conexión y vuelve a abrir la ventana.';
            return;
        }
        if (!mapa) {
            mapa = L.map(mapaCaja, { zoomControl: true, minZoom: 10 }).setView([6.2442, -75.5812], 12);
            L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
                maxZoom: 19, attribution: '&copy; OpenStreetMap'
            }).addTo(mapa);
        }
        if (capas) capas.remove();
        capas = L.featureGroup().addTo(mapa);
        // La ventana acaba de mostrarse: el mapa tiene que medir su caja otra vez
        setTimeout(function () { mapa.invalidateSize(); }, 60);

        fetch('/api/alertas-empresa/' + a.id + '/mapa/', { headers: { 'Accept': 'application/json' } })
            .then(function (r) { return r.json().then(function (d) { if (!r.ok) throw new Error(d.error); return d; }); })
            .then(function (datos) {
                if (pedido !== pedidoMapa) return;
                dibujarMapa(datos);
            })
            .catch(function (e) {
                if (pedido !== pedidoMapa) return;
                mapaTexto.textContent = (e && e.message) || 'No pudimos cargar el mapa. Revisa tu conexión.';
            });
    }

    function dibujarMapa(datos) {
        const enfoque = [];
        const tinta = colorVar('--tinta', '#080707');
        const rojo = colorVar('--rojo-interfaz', '#D4121A');
        const gris = colorVar('--gris-texto', '#5B646B');
        let lineaRuta = null;

        if (datos.ruta) {
            const color = colorRuta(datos.ruta.id);
            const linea = datos.ruta.linea;
            const r = datos.ruta.retorno;
            if (datos.ruta.traslado.length > 1) {
                L.polyline(datos.ruta.traslado, { color: gris, weight: 4, opacity: 0.8, dashArray: '2 7' }).addTo(capas);
            }
            if (r) {
                // La ida continua y la vuelta punteada, como en el editor de rutas
                L.polyline(linea.slice(0, r + 1), { color: color, weight: 5, opacity: 0.85 }).addTo(capas);
                L.polyline(linea.slice(r), { color: color, weight: 5, opacity: 0.7, dashArray: '8 8' }).addTo(capas);
            } else {
                L.polyline(linea, { color: color, weight: 5, opacity: 0.85 }).addTo(capas);
            }
            lineaRuta = L.polyline(linea);
            leyenda(color, 'Ruta ' + datos.ruta.codigo + ' · ' + datos.ruta.nombre + (r ? ' (la vuelta, punteada)' : ''));
            if (datos.ruta.traslado.length > 1) leyenda(gris, 'Traslado al inicio, sin pasajeros', true);
        }
        if (datos.punto) {
            const p = [datos.punto.latitud, datos.punto.longitud];
            L.circleMarker(p, { radius: 9, color: rojo, weight: 3, fillColor: rojo, fillOpacity: 0.35 })
                .bindTooltip(datos.punto.texto).addTo(capas);
            enfoque.push(p);
            leyenda(rojo, datos.punto.texto);
        }
        datos.buses.forEach(function (b) {
            const p = [b.latitud, b.longitud];
            L.circleMarker(p, { radius: 7, color: colorVar('--blanco', '#FEFEFE'), weight: 2, fillColor: tinta, fillOpacity: 1 })
                .bindTooltip(b.placa, { permanent: true, direction: 'top', offset: [0, -6] }).addTo(capas);
            enfoque.push(p);
            leyenda(tinta, 'Bus ' + b.placa + ': última ubicación a las ' + b.hora);
        });
        if (datos.sin_ubicacion.length) {
            const li = el('li', 'ae-leyenda', (datos.sin_ubicacion.length > 1 ? 'Los buses ' : 'El bus ')
                + datos.sin_ubicacion.join(' y ') + ' no ' + (datos.sin_ubicacion.length > 1 ? 'han' : 'ha')
                + ' enviado su ubicación en los últimos ' + datos.minutos + ' min.');
            mapaLeyenda.appendChild(li);
        }
        if (!datos.buses.length && datos.punto === null && !datos.ruta) {
            mapaTexto.textContent += ' No hay datos para mostrar en el mapa.';
        }

        setTimeout(function () {
            mapa.invalidateSize();
            // Primero lo que pasó (buses o punto) y alrededor la ruta; si no hay nada de eso, toda la ruta
            if (enfoque.length) mapa.fitBounds(L.latLngBounds(enfoque).pad(enfoque.length > 1 ? 0.6 : 0), { maxZoom: 16, padding: [40, 40] });
            else if (lineaRuta) mapa.fitBounds(lineaRuta.getBounds(), { padding: [30, 30] });
            if (enfoque.length === 1) mapa.setView(enfoque[0], 16);
        }, 80);
    }

    // ---------- Al cargar ----------
    // Desde el menú (/alertas/?vista=empresa) o si la última vez se estaba aquí, se abre en esta pestaña
    const parametros = new URLSearchParams(window.location.search);
    const pedida = parametros.get('vista');
    if (pedida === 'empresa' || (!pedida && recordada() === 'empresa')) {
        document.querySelector('.al-pestanas--vista .al-pestana[data-vista="empresa"]').click();
    }

    // Vino de «Ver la alerta» con una alerta que no estaba en la lista: se abre su detalle (una sola vez)
    const verId = parametros.get('ver');
    if (verId) {
        const url = new URL(window.location.href);
        url.searchParams.delete('ver');
        history.replaceState(null, '', url.pathname + url.search);
        if (!ventanas || !ventanas.abrirDetalle(verId)) {
            avisoPendiente = 'Esa alerta ya no está: puede que la hayan descartado o que ya no sea de tus rutas.';
            avisar(avisoPendiente);
        }
    }
});
