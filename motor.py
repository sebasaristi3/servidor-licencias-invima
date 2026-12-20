# -*- coding: utf-8 -*-
"""
MOTOR de automatizacion InvimAgil - "Agregar Ingrediente"
==========================================================
Este archivo NO se le entrega al cliente. Vive en el servidor de licencias y
se le envia al lanzador (Automatizacion_INVIMA.pyw) en cada corrida, solo
despues de validar que la licencia existe, esta activa y que el equipo esta
dentro del limite de la licencia. El lanzador lo ejecuta EN MEMORIA: nunca
queda escrito en el disco del cliente.

Consecuencia practica: quien copie el lanzador sin una licencia valida no
obtiene nada de esto -- ni los IDs de los campos (la "receta") ni la logica
paso a paso que esta aqui abajo.

Este archivo NO se importa desde main.py: el servidor lo lee como texto y lo
entrega tal cual (ver el endpoint /motor/agregar-ingrediente). Por eso puede
usar nombres que aqui no estan definidos (log, CAMPOS, sync_playwright, ...):
el lanzador se los inyecta al ejecutarlo. La lista completa esta en
cargar_motor() del lanzador; si aqui se agrega una dependencia nueva, hay que
agregarla tambien alla.

Nombres inyectados por el lanzador:
    funciones : log, mostrar_popup, reportar_uso, ruta_captura,
                chrome_escuchando, abrir_chrome_automatizacion
    datos     : CAMPOS, CARPETA_CAPTURAS
    modulos   : time, unicodedata, sync_playwright, os, json

Para actualizar el motor de TODOS los clientes: editar este archivo, subir el
cambio a GitHub y dejar que Railway redespliegue. No hay que reinstalar nada
en el equipo de ningun cliente ni recompilar nada.
"""

# Se sube a mano con cada cambio de logica. El lanzador lo reporta junto con
# su propia version en el panel de administracion (ej. "2.0.0+motor1.0.0"),
# para poder saber con que motor corrio cada trabajo.
VERSION_MOTOR = "1.8.0"


# Ritmo "visual" del diligenciamiento. Antes cada campo usaba un delay de
# tecleo distinto (25/30/40 ms por caracter) sin ninguna razon tecnica -- era
# simplemente el valor que se probo en su momento. Eso hacia que los campos
# que NO dependen de una llamada al backend (Tipo, Cantidad, Unidad de medida)
# se vieran practicamente instantaneos en el video, mientras que Listado de
# referencia (que si hace una busqueda real contra INVIMA mientras se escribe)
# se veia lento en comparacion. Unificamos el tecleo a un solo ritmo y le
# agregamos una pausa visual corta SOLO a los campos instantaneos por
# naturaleza, para que el flujo completo se vea mas parejo. A Listado de
# referencia (y a Ingrediente/Función, que tambien dependen de la red) NO se
# les agrega esta pausa extra: ese tiempo de espera no lo pone el script sino
# la respuesta de INVIMA, asi que sumarle pausa encima solo los haria MAS
# lentos, no mas rapidos.
RETRASO_TIPEO_MS = 45
PAUSA_VISUAL_MS = 450

# "Interruptor" para el campo Listado de referencia. Si INVIMA cambia el
# formulario y deja de mostrar este campo (o lo vuelve a mostrar mas
# adelante), se controla desde aqui -- sin tocar ni borrar la logica que ya
# existe para manejarlo (existe_campo/seleccionar_simple siguen intactas).
#   True  = saltar el campo siempre, sin importar que diga el Excel.
#   False = comportamiento normal (detectar si aparece y diligenciarlo).
SALTAR_LISTADO_REFERENCIA = True


def get_page(playwright):
    """Se conecta al Chrome real ya abierto (con sesion ya logueada), sin tocar credenciales."""
    # 127.0.0.1 explicito (no "localhost"): en Windows, "localhost" a veces
    # resuelve a la direccion IPv6 (::1), donde Chrome no esta escuchando.
    browser = playwright.chromium.connect_over_cdp("http://127.0.0.1:9222")
    context = browser.contexts[0]
    page = context.pages[0] if context.pages else context.new_page()
    return browser, page


def esperar_panel_opciones(page, timeout=3000):
    """Espera a que aparezca un panel de opciones (overlay) visible en pantalla."""
    page.wait_for_selector(
        ".ant-select-dropdown:not(.ant-select-dropdown-hidden), .cdk-overlay-pane",
        timeout=timeout,
        state="visible",
    )


def abrir_desplegable(page, input_id: str, intentos: int = 4) -> bool:
    """
    Hace clic en un campo de tipo select y CONFIRMA que su panel de opciones
    realmente se abrio. Reintenta si no.

    Por que existe (2026-12-19): el script hacia clic y se ponia a teclear de
    una, sin comprobar nada. Cuando el clic se perdia -- tipicamente porque el
    panel del campo anterior (Tipo) todavia se estaba cerrando encima y se
    comia el evento -- el texto SI entraba al input, pero la lista nunca se
    abria, asi que no habia busqueda ni opciones que clickear. En pantalla se
    veia el nombre escrito en el campo y ningun desplegable, y el script
    terminaba reportando "sin match" tras 10s. A mano no pasaba porque una
    persona se demora varios segundos entre un campo y otro.
    """
    for _ in range(intentos):
        try:
            page.click(f"#{input_id}")
        except Exception:
            pass
        try:
            esperar_panel_opciones(page, timeout=2000)
            return True
        except Exception:
            # No se presiona Escape aqui a proposito: solo se le da tiempo a
            # que termine de cerrarse lo que haya quedado encima.
            page.wait_for_timeout(500)
    return False


def normalizar(texto: str) -> str:
    """
    Quita tildes, mayusculas y espacios de sobra para comparar texto.
    Necesario porque la UI de INVIMA no siempre usa tildes aunque el dato
    "correcto" si las tenga (ej. el Excel dice 'Unión Europea (UE)' pero en
    pantalla aparece 'Union Europea (UE)', sin tilde).
    """
    texto = " ".join(texto.strip().split()).casefold()
    texto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in texto if not unicodedata.combining(c))


def opcion_que_coincide(panel_locator, texto_buscado: str):
    """
    Busca, entre las opciones visibles de un panel locator, la que coincide
    con texto_buscado comparando de forma flexible (normalizar()).
    Devuelve el locator de esa opcion especifica, o None si no hay match.
    """
    objetivo = normalizar(texto_buscado)
    total = panel_locator.count()
    for i in range(total):
        opcion = panel_locator.nth(i)
        texto_opcion = opcion.inner_text().strip()
        if normalizar(texto_opcion) == objetivo:
            return opcion
    return None


def click_opcion(panel_locator, texto_buscado: str, timeout_exacto=2500) -> bool:
    """
    Hace clic en la opcion que coincide con texto_buscado, combinando dos
    estrategias:

    1. PRIMERO el mecanismo nativo de Playwright (get_by_text + click con
       reintento automatico): es el que nos funciono de forma confiable en
       la primera prueba, porque Playwright reintenta solo mientras el
       elemento este listo para el clic (util si el panel todavia se esta
       terminando de pintar).
    2. Si eso no aparece en 'timeout_exacto', cae al comparador flexible
       (ignora tildes/mayusculas) -- necesario porque la UI no siempre
       escribe el texto exactamente igual al del Excel.

    Esto evita el problema que tuvimos al cambiar a SOLO comparacion manual:
    esa lee el texto una sola vez sin reintentar, asi que si el panel aun no
    terminaba de renderizar en ese instante exacto, se quedaba sin hacer clic.
    """
    exacto = panel_locator.get_by_text(texto_buscado, exact=True)
    try:
        exacto.first.click(timeout=timeout_exacto)
        return True
    except Exception:
        pass

    opcion = opcion_que_coincide(panel_locator, texto_buscado)
    if opcion is not None:
        try:
            opcion.click(timeout=2000)
            return True
        except Exception:
            pass
    return False


def seleccionar_simple(page, input_id: str, texto: str, pausa_final_ms: int = 0):
    """
    Para selects de una sola opcion sin ambiguedad (Tipo, Listado de referencia, Unidad de medida).
    Escribe el texto (si el campo permite busqueda) o simplemente abre y clickea la opcion visible
    cuyo texto coincide EXACTO -- un clic real de Playwright ya es un evento confiable (CDP),
    no hace falta el truco de teclado que usamos con la extension de Chrome.

    pausa_final_ms: pausa visual OPCIONAL despues de seleccionar, antes de pasar
    al siguiente campo. Solo se le pasa un valor a campos que son instantaneos
    por naturaleza (Tipo, Unidad de medida); Listado de referencia se deja en 0
    porque ya tarda lo suyo esperando la respuesta de INVIMA.
    """
    page.click(f"#{input_id}")
    try:
        page.keyboard.type(texto, delay=RETRASO_TIPEO_MS)
    except Exception:
        pass  # si no es un input de busqueda, el click ya abrio el panel sin necesitar escribir
    esperar_panel_opciones(page)

    panel = page.locator(
        f".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option-content, "
        f".cdk-overlay-pane [role='option']"
    )

    if not click_opcion(panel, texto):
        log(f"[AVISO] No hubo match para '{texto}' en #{input_id} (ni ignorando tildes/mayusculas). Revisar texto del Excel.")
        page.keyboard.press("Escape")
        return False

    if pausa_final_ms:
        page.wait_for_timeout(pausa_final_ms)

    return True


def seleccionar_ingrediente(page, texto_completo: str):
    """
    Campo de autocompletado real ("Busque un ingrediente por nombre"): hay que
    ESCRIBIR y esperar la llamada al backend que trae las sugerencias. Se hace
    match EXACTO (no 'contains') para no seleccionar por error un ingrediente
    distinto que solo comparte texto parcial (ej. escribir 'WATER' no debe
    seleccionar 'WATER BUFFALO HORN EXTRACT').

    OJO con el orden (error cometido en el motor 1.1.0): aqui NO se puede
    esperar a que el panel aparezca antes de teclear, porque este campo no
    despliega ninguna lista hasta que hay texto y el backend responde. Es lo
    contrario de Función, que si abre su lista con solo hacer clic.

    Se reintenta el ciclo completo (clic -> escribir -> esperar opciones)
    varias veces: si el primer intento no produce lista -- tipicamente porque
    el clic se perdio con el panel del campo anterior cerrandose encima -- el
    segundo suele funcionar, en vez de dar la fila por perdida.
    """
    panel = page.locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden), .cdk-overlay-pane")

    # El catalogo depende del Tipo recien elegido, asi que el campo puede
    # tardar un instante en quedar utilizable.
    try:
        page.wait_for_selector(f"#{CAMPOS['ingrediente']}:not([disabled])", timeout=5000)
    except Exception:
        pass

    for intento in range(1, 4):
        try:
            page.click(f"#{CAMPOS['ingrediente']}")
        except Exception:
            pass
        page.wait_for_timeout(300)

        # Limpiar lo que haya quedado de un intento anterior antes de escribir.
        try:
            page.keyboard.press("Control+a")
        except Exception:
            pass
        page.keyboard.type(texto_completo, delay=RETRASO_TIPEO_MS)

        # Es una busqueda real contra el backend de INVIMA (no una lista
        # local): el tiempo de respuesta varia de una corrida a otra.
        limite = time.time() + 8
        while time.time() < limite:
            try:
                panel.get_by_text(texto_completo, exact=True).first.click(timeout=500)
                return True
            except Exception:
                pass
            page.wait_for_timeout(400)

        if intento < 3:
            log(f"[AVISO] Ingrediente '{texto_completo}': sin opciones en el intento {intento}. Reintentando...")

    # --- Si llegamos aqui, dejar constancia de QUE habia en pantalla ---
    try:
        valor = page.locator(f"#{CAMPOS['ingrediente']}").input_value()
    except Exception as e:
        valor = f"(no se pudo leer: {e})"
    try:
        n_paneles = panel.count()
        textos = " / ".join(t.strip().replace("\n", " ")[:80] for t in panel.all_inner_texts())[:240] if n_paneles else ""
    except Exception as e:
        n_paneles, textos = -1, f"(error: {e})"
    log(f"[AVISO] Sin match para ingrediente '{texto_completo}' tras 3 intentos.")
    log(f"        Texto que quedo en el campo: {valor!r}")
    log(f"        Paneles de opciones visibles: {n_paneles}. Contenido: {textos!r}")
    if n_paneles == 0:
        log("        -> La lista nunca se abrio: INVIMA no devolvio sugerencias para ese texto.")
    else:
        log("        -> Habia lista, pero ninguna opcion coincide EXACTAMENTE con ese texto.")
    try:
        page.screenshot(path=ruta_captura(f"debug_ingrediente_{int(time.time())}.png"))
    except Exception:
        pass
    page.keyboard.press("Escape")
    return False


def seleccionar_funciones(page, funciones_texto: str) -> bool:
    """
    Función es un select MULTIPLE (checkboxes). funciones_texto puede traer
    varios valores separados por coma, ej: "SOLVENTE, HUMECTANTE".
    Cada opcion se busca y se clickea sin cerrar el panel entre una y otra.
    Devuelve True solo si TODOS los valores pedidos se pudieron marcar --
    antes esto no se revisaba en ningun lado, asi que una Función que
    fallaba en silencio no impedia que el script le diera click a Guardar.
    """
    valores = [v.strip() for v in funciones_texto.split(",") if v.strip()]

    # "Función" depende del Ingrediente ya elegido: sus opciones se cargan
    # (llamada al backend) justo despues de seleccionar el ingrediente, asi
    # que puede tardar un instante en habilitarse. Si el atributo disabled
    # no aplica aqui, el timeout simplemente se ignora y seguimos.
    try:
        page.wait_for_selector(f"#{CAMPOS['funcion']}:not([disabled])", timeout=5000)
    except Exception:
        pass
    page.wait_for_timeout(500)  # margen extra por si el campo recien se habilito

    if not abrir_desplegable(page, CAMPOS["funcion"]):
        log("[AVISO] El desplegable de Función no se abrio despues de varios intentos.")
        return False

    # Mismo problema que tuvimos con Ingrediente: sus opciones tampoco usan
    # role="option", asi que acotar a eso hacia que el script buscara en el
    # lugar equivocado (encontraba "algo" en otro panel de la pagina, pero
    # nunca lo que realmente se ve en pantalla). Usamos el contenedor
    # completo y texto literal, igual que con Ingrediente.
    panel = page.locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden), .cdk-overlay-pane")

    todas_ok = True
    for valor in valores:
        page.keyboard.press("Control+a")  # limpiar busqueda anterior antes de escribir la siguiente
        page.keyboard.type(valor, delay=RETRASO_TIPEO_MS)

        limite = time.time() + 6
        clickeado = False
        while time.time() < limite:
            opcion = panel.get_by_text(valor, exact=True)
            try:
                opcion.first.click(timeout=400)
                clickeado = True
                break
            except Exception:
                pass
            page.wait_for_timeout(300)

        if not clickeado:
            log(f"[AVISO] Función '{valor}' no encontrada tras varios intentos.")
            todas_ok = False
            continue
        # en un select multiple, el panel normalmente sigue abierto tras clickear

    page.keyboard.press("Escape")  # cerrar el panel al terminar de marcar todas las funciones
    return todas_ok


def existe_campo(page, input_id: str, timeout=1500) -> bool:
    """
    Revisa si un campo aparece en el formulario, sin quedarse el timeout
    completo de Playwright (30s) esperando algo que nunca va a aparecer.
    Usado para 'Listado de referencia': INVIMA NO muestra ese campo para
    ingredientes que no tienen ningun listado asociado (26 casos conocidos
    en el catalogo, ej. WATER) -- antes el script se quedaba esperando ese
    campo indefinidamente (hasta el timeout) y la fila fallaba sin razon.
    """
    try:
        page.wait_for_selector(f"#{input_id}", state="visible", timeout=timeout)
        return True
    except Exception:
        return False


def diligenciar_cantidad(page, valor):
    """
    Antes se usaba page.fill(), que pone el valor completo de un solo golpe --
    por eso en el video este campo se veia "instantaneo" comparado con los
    demas (no hay tecleo que ver). Lo cambiamos a tecleo caracter por caracter
    al mismo ritmo que el resto de los campos (RETRASO_TIPEO_MS), mas la misma
    pausa visual final, para que no se sienta tan brusco frente a Tipo/Unidad.
    """
    campo = page.locator(f"#{CAMPOS['cantidad']}")
    campo.click()
    campo.fill("")  # por si habia quedado un valor de un intento anterior
    page.keyboard.type(str(valor), delay=RETRASO_TIPEO_MS)
    page.wait_for_timeout(PAUSA_VISUAL_MS)


def ajustar_nanomaterial(page, es_nano: bool):
    """Solo hace clic si el estado actual del switch difiere del pedido (empieza en 'false'/No)."""
    switch = page.locator(f"#{CAMPOS['switch_nanomaterial']}")
    estado_actual = switch.get_attribute("aria-checked") == "true"
    if estado_actual != es_nano:
        switch.click()


# Nombres que puede llevar el boton que confirma el modal, en orden de
# preferencia. INVIMA abre modales de "agregar ingrediente" muy parecidos
# desde varias pantallas y no siempre rotulan igual el boton.
NOMBRES_BOTON_GUARDAR = ("Guardar", "Aceptar", "Agregar", "Añadir", "Confirmar")


_modal_reportado = False  # para informar una sola vez por corrida


def modal_del_campo(page, input_id: str):
    """
    Encuentra el contenedor del modal que tiene DENTRO el campo indicado.

    Devuelve (locator, como_se_encontro) o (None, motivo). Se prueban varias
    formas porque INVIMA no usa siempre el mismo tipo de contenedor, y se
    informa cual funciono para poder depurarlo desde el log del cliente.

    Cuando varios contenedores contienen el campo (modales anidados: un
    "Agregar Ingrediente" abierto encima de un "Editar formula marco"), se
    toma el ULTIMO del DOM, que es el que se abrio de ultimo y por lo tanto
    el que esta encima.
    """
    campo = page.locator(f"#{input_id}")
    for sel in (".ant-modal-wrap", ".ant-modal", ".cdk-dialog-container",
                "[role='dialog']", ".ant-drawer-content"):
        try:
            cand = page.locator(sel).filter(has=campo)
            n = cand.count()
            if n > 0:
                return cand.last, f"{sel} ({n} coincidencia(s), se usa la ultima)"
        except Exception:
            continue
    # Ultimo recurso: subir por el DOM desde el campo.
    try:
        anc = campo.locator(
            "xpath=ancestor::*[contains(@class,'ant-modal') or @role='dialog'][1]"
        )
        if anc.count() > 0:
            return anc.last, "eje ancestor"
    except Exception:
        pass
    return None, "ningun contenedor de modal contiene el campo"


def boton_guardar_del_modal(page):
    """
    El boton que confirma el modal "Agregar Ingrediente", sea cual sea la
    pantalla de INVIMA desde la que se abrio. Devuelve None si no logra
    identificarlo con certeza.

    NO hay respaldo de "usar cualquier Guardar de la pagina". Se intento en
    la version 1.4.0 y salio caro: el respaldo hizo clic en el Guardar del
    formulario de atras y INVIMA guardo el modulo entero de forma parcial
    ("Senor usuario, el modulo se encuentra guardado parcialmente"), que no
    era en absoluto lo que se pretendia. En un tramite ante un ente regulador
    es preferible fallar y detenerse que hacer clic en un boton que no
    estamos seguros de haber identificado.
    """
    global _modal_reportado
    modal, como = modal_del_campo(page, CAMPOS["ingrediente"])
    if modal is None:
        log(f"[AVISO] No se pudo identificar el modal del ingrediente: {como}.")
        return None
    if not _modal_reportado:
        # Una sola vez por corrida, no una por fila. Sirve sobre todo al
        # estrenar una pantalla nueva de INVIMA: dice si acertamos con la
        # primera estrategia o si estamos dependiendo de una de las ultimas,
        # que seria una situacion fragil aunque funcione hoy.
        log(f"Modal localizado por: {como}")
        _modal_reportado = True
    for nombre in NOMBRES_BOTON_GUARDAR:
        try:
            boton = modal.get_by_role("button", name=nombre)
            n = boton.count()
            if n > 0:
                return boton.last
        except Exception:
            continue
    try:
        primario = modal.locator("button.ant-btn-primary")
        if primario.count() > 0:
            log("[AVISO] El modal no tiene un boton con nombre conocido; se usa su boton "
                f"primario. Modal localizado por: {como}.")
            return primario.last
    except Exception:
        pass
    log(f"[AVISO] Se encontro el modal ({como}) pero no un boton para confirmarlo.")
    return None


def click_anadir_ingrediente(page):
    """
    Abre el modal. Igual que con Guardar, el boton para anadir puede aparecer
    mas de una vez en la pagina (por ejemplo uno por cada tabla); se usa el
    primero que este realmente VISIBLE, en vez del primero del DOM, que puede
    estar oculto en una seccion colapsada.
    """
    # Primero el texto de la receta; si esa pantalla lo rotula distinto, se
    # prueban variantes. get_by_role ignora mayusculas y hace coincidencia
    # parcial, asi que "Agregar ingrediente" tambien cae en "Agregar".
    intentos = [("receta", page.locator(CAMPOS["boton_anadir"]))]
    for texto in ("Añadir Ingrediente", "Agregar Ingrediente", "Nuevo Ingrediente"):
        intentos.append((texto, page.get_by_role("button", name=texto)))

    for etiqueta, loc in intentos:
        try:
            for i in range(loc.count()):
                if loc.nth(i).is_visible():
                    loc.nth(i).click()
                    if etiqueta != "receta":
                        log(f"[AVISO] El boton de la receta no estaba; se abrio el modal con '{etiqueta}'.")
                    return
        except Exception:
            continue

    raise RuntimeError(
        "No se encontro ningun boton visible para abrir el modal de ingrediente. "
        "Verifica que estes en la pantalla correcta de InvimAgil."
    )


def modal_sigue_abierto(page) -> bool:
    """El modal esta abierto mientras su campo Ingrediente siga visible."""
    try:
        return page.locator(f"#{CAMPOS['ingrediente']}").is_visible()
    except Exception:
        return False


# Textos con los que INVIMA rechaza un ingrediente por el DATO y no por un
# fallo de la automatizacion. Se comparan sin tildes ni mayusculas.
# El primero es el mensaje real, visto el 2026-12-19:
#   "No se permite agregar el mismo ingrediente dos veces en la misma composicion."
# Ojo: no dice "repetido" ni "duplicado" ni "ya existe" -- por eso la primera
# version de esta lista, escrita a partir de suposiciones, no lo reconocia.
MOTIVOS_PARA_OMITIR = (
    "dos veces",
    "mismo ingrediente",
    "repetid",
    "duplicad",
    "ya existe",
    "ya se encuentra",
    "ya fue agregad",
    "ya esta agregad",
    "ya fue registrad",
)


def errores_de_campo(page) -> list:
    """
    Errores de validacion pegados a un campo del formulario ("Campo
    requerido" y similares). Son BLOQUEANTES: si hay alguno, el formulario
    quedo mal diligenciado, o sea que fallo la automatizacion, y hay que
    detenerse para revisar.
    """
    salida = []
    try:
        loc = page.locator(".ant-form-item-explain-error, .ant-form-item-explain")
        for i in range(loc.count()):
            txt = loc.nth(i).inner_text().strip()
            if txt and txt not in salida:
                salida.append(txt)
    except Exception:
        pass
    return salida


def avisos_de_plataforma(page) -> list:
    """
    Mensajes que INVIMA muestra como notificacion flotante, "toast" o alerta
    -- no pegados a un campo. Aqui es donde aparece el rechazo por regla de
    negocio, como el de ingrediente repetido.
    """
    # Solo notificaciones y "toasts" REALES. Se probo incluir .ant-alert y
    # [role='alert'] y fue un error: esta pantalla de INVIMA usa esos mismos
    # contenedores para sus paneles de ayuda (los textos largos sobre la
    # Decision 833), asi que el log se llenaba de parrafos normativos y el
    # mensaje util quedaba enterrado.
    selectores = (
        ".ant-notification-notice-message, .ant-notification-notice-description",
        ".ant-message-notice-content",
    )
    salida = []
    for sel in selectores:
        try:
            loc = page.locator(sel)
            for i in range(loc.count()):
                txt = " ".join(loc.nth(i).inner_text().split())
                # Un aviso real es corto. Un parrafo largo es contenido de la
                # pagina que se colo, no un mensaje dirigido al usuario.
                if txt and len(txt) <= 300 and txt not in salida:
                    salida.append(txt)
        except Exception:
            pass
    return salida


def motivo_para_omitir(avisos: list):
    """
    Devuelve el motivo si alguno de los avisos de plataforma es un rechazo
    conocido del dato; si no, None.

    El criterio de seguridad NO esta aqui sino en quien llama: se exige
    ademas que no haya ningun error pegado a un campo. Esa separacion es
    mejor que la de la version 1.5.0, que exigia reconocer TODOS los
    mensajes: un "toast" viejo que siguiera en pantalla bastaba para
    detener el lote sin razon.
    """
    for m in avisos:
        plano = normalizar(m)
        if any(patron in plano for patron in MOTIVOS_PARA_OMITIR):
            return m
    return None


def cerrar_modal(page) -> bool:
    """
    Cierra el modal abierto sin guardar, para poder seguir con la fila
    siguiente. Devuelve True si quedo cerrado.
    """
    modal, _ = modal_del_campo(page, CAMPOS["ingrediente"])
    try:
        if modal is not None:
            for nombre in ("Cancelar", "Cerrar"):
                boton = modal.get_by_role("button", name=nombre)
                if boton.count() > 0:
                    boton.last.click(timeout=4000)
                    break
            else:
                page.keyboard.press("Escape")
        else:
            page.keyboard.press("Escape")
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
    try:
        page.wait_for_selector(f"#{CAMPOS['ingrediente']}", state="hidden", timeout=5000)
        return True
    except Exception:
        return False


def agregar_ingrediente(page, fila: dict):
    """
    Devuelve (estado, detalle):
      "ok"      -> INVIMA acepto y guardo la fila.
      "omitida" -> INVIMA la rechazo por un motivo conocido del dato (ej.
                   ingrediente repetido). Se cierra el modal y se sigue.
      "error"   -> cualquier otra cosa. El proceso se detiene.
    """
    click_anadir_ingrediente(page)
    page.wait_for_selector(f"#{CAMPOS['tipo']}", state="visible", timeout=5000)

    ok_tipo = seleccionar_simple(page, CAMPOS["tipo"], str(fila["tipo"]), pausa_final_ms=PAUSA_VISUAL_MS)
    ok_ingrediente = seleccionar_ingrediente(page, str(fila["ingrediente"]))

    if not ok_ingrediente:
        # "Función" depende de que haya un ingrediente seleccionado -- si no
        # lo hay, el campo sigue deshabilitado y un clic ahi se cuelga
        # reintentando hasta el timeout (30s) y tumba todo el script.
        # Mejor cortar esta fila aqui mismo. No cerramos el modal (ni
        # Cancelar ni Escape) para que quede visible tal cual quedo --
        # el proceso se va a detener de todas formas (ver run_batch).
        log(f"[AVISO] Fila incompleta, no se guarda (fallo el ingrediente): {fila}")
        return "error", "no se pudo seleccionar el ingrediente"

    ok_funcion = seleccionar_funciones(page, str(fila["funcion"]))

    if SALTAR_LISTADO_REFERENCIA:
        ok_listado = True
    else:
        # "Listado de referencia" no aparece en el formulario para ingredientes
        # que no tienen ningun listado asociado (ver existe_campo). Si el Excel
        # no pedia ningun valor para esta fila, es el caso esperado y se salta
        # sin marcar error. Si el Excel SI traia un valor pero el campo no
        # aparecio, es una inconsistencia real -- se marca como fallo para que
        # alguien lo revise (en vez de seguir como si nada).
        valor_listado = fila.get("listado_referencia")
        valor_listado = "" if valor_listado is None else str(valor_listado).strip()
        if existe_campo(page, CAMPOS["listado_referencia"]):
            ok_listado = seleccionar_simple(page, CAMPOS["listado_referencia"], valor_listado)
        elif valor_listado and valor_listado.lower() not in ("nan", "none"):
            log(f"[AVISO] El campo 'Listado de referencia' no aparecio en el formulario, pero el Excel pedia '{valor_listado}'. Revisar manualmente.")
            ok_listado = False
        else:
            ok_listado = True  # ingrediente sin listados de referencia (caso esperado)

    diligenciar_cantidad(page, fila["cantidad"])
    ok_unidad = seleccionar_simple(page, CAMPOS["unidad_medida"], str(fila["unidad_medida"]), pausa_final_ms=PAUSA_VISUAL_MS)

    ajustar_nanomaterial(page, str(fila.get("nanomaterial", "No")).strip().lower() in ("si", "sí", "true", "1"))

    if not (ok_tipo and ok_funcion and ok_listado and ok_unidad):
        # Antes esta condicion no incluia ok_funcion ni ok_unidad -- por eso
        # con "Función" fallida igual se intentaba Guardar.
        log(f"[AVISO] Fila incompleta, no se guarda: {fila} "
            f"(tipo={ok_tipo}, funcion={ok_funcion}, listado={ok_listado}, unidad={ok_unidad})")
        return "error", "no se pudieron diligenciar todos los campos"

    boton = boton_guardar_del_modal(page)
    if boton is None:
        log("[AVISO] No se hace clic en nada: no se pudo identificar con certeza el boton "
            "del modal. Se prefiere detenerse antes que tocar otro boton de la pagina.")
        return "error", "no se pudo identificar el boton que confirma el modal"
    boton.click(timeout=10000)

    # Verificacion real de exito: el modal SOLO se cierra si INVIMA acepto el
    # formulario. Antes se verificaba si el texto del ingrediente aparecia en
    # algun lado de la pantalla -- pero ese texto sigue ahi mismo, en el
    # campo que acabamos de escribir, aunque el modal nunca se haya cerrado
    # por un error de validacion ("Campo requerido"). Por eso el script se
    # "autoenganaba" y reportaba exito con el modal todavia abierto.
    # Se espera a que desaparezca el CAMPO Ingrediente, no el boton "Guardar":
    # hay dos botones con ese nombre y el de atras nunca se oculta, asi que
    # esperarlo daba un falso fallo incluso cuando el guardado habia salido
    # bien. El campo Ingrediente, en cambio, solo existe dentro del modal.
    try:
        page.wait_for_selector(f"#{CAMPOS['ingrediente']}", state="hidden", timeout=8000)
        return "ok", ""
    except Exception:
        pass

    # El modal sigue abierto: INVIMA rechazo el formulario. Que tan grave es
    # depende de lo que diga.
    errores_campo = errores_de_campo(page)
    avisos = avisos_de_plataforma(page)
    try:
        page.screenshot(path=ruta_captura(f"error_ingrediente_{int(time.time())}.png"))
    except Exception:
        pass

    # Un error pegado a un campo significa que el formulario quedo mal
    # diligenciado: eso es un fallo de la automatizacion y nunca se omite.
    motivo = None if errores_campo else motivo_para_omitir(avisos)
    if motivo:
        # Rechazo conocido del dato (ej. ingrediente repetido): no es un fallo
        # de la automatizacion y no tiene sentido detener todo el lote por el.
        # Se cierra el modal y se sigue con la fila siguiente; al final se
        # listan todas las omitidas.
        log(f"[OMITIDA] INVIMA rechazo este ingrediente: {motivo}")
        if not cerrar_modal(page):
            log("[AVISO] No se pudo cerrar el modal para continuar con la fila siguiente.")
            return "error", f"rechazado ({motivo}) y el modal no se pudo cerrar"
        return "omitida", motivo

    todos = errores_campo + avisos
    log(f"[AVISO] El modal no se cerro despues de 'Guardar' -- INVIMA rechazo el formulario.")
    if errores_campo:
        log(f"        Errores en campos (no se omite, se detiene): {errores_campo}")
    if avisos:
        log(f"        Avisos de la plataforma: {avisos}")
    return "error", "; ".join(todos) if todos else "el modal no se cerro y no hubo mensaje visible"


def leer_filas_excel(excel_path: str):
    """
    Lee el Excel con openpyxl puro (sin pandas). En varios equipos, el 'Control
    de aplicaciones inteligente' de Windows bloquea los modulos nativos
    compilados que trae pandas por detras; openpyxl no los necesita.
    """
    from openpyxl import load_workbook

    wb = load_workbook(excel_path, data_only=True)
    ws = wb.active

    filas = list(ws.iter_rows(values_only=True))
    encabezados = [str(h).strip() for h in filas[0]]

    registros = []
    for fila in filas[1:]:
        if all(v is None for v in fila):
            continue
        registros.append(dict(zip(encabezados, fila)))
    return registros


def run_batch(excel_path: str):
    global _modal_reportado
    _modal_reportado = False
    registros = leer_filas_excel(excel_path)
    resultados = []
    omitidas = []  # filas que INVIMA rechazo por un motivo conocido del dato
    inicio_batch = time.time()
    ingrediente_fallido = None  # se llena abajo solo si el proceso se detiene por un error

    if not chrome_escuchando():
        log("No se encontro el Chrome de automatizacion abierto. Abriendolo ahora...")
        if not abrir_chrome_automatizacion():
            log("[ERROR] No se pudo abrir Chrome automaticamente. Verifica que Google Chrome este instalado.")
            return
        log("Chrome se abrio en una ventana aparte. Si es la primera vez, inicia sesion en InvimAgil ahi mismo.")

    with sync_playwright() as p:
        browser, page = get_page(p)

        # No navega solo: usa la pagina que ya este abierta en Chrome.
        # Asi te aseguras de estar parado en la seccion de Composicion del
        # producto correcto antes de correr el script (y asi va a funcionar
        # despues con el cliente: el ya esta ubicado en la pantalla correcta).
        if "invimagil" not in page.url:
            log(f"[AVISO] La pestana activa no parece ser InvimAgil (url actual: {page.url}).")
            log("Ubicate en la seccion de Composicion del producto y vuelve a correr el programa.")
            browser.close()
            return

        log(f"Se van a procesar {len(registros)} ingrediente(s)...")

        for i, fila in enumerate(registros):
            inicio = time.time()
            log(f"Fila {i + 1}/{len(registros)}: procesando '{fila.get('ingrediente')}'...")
            try:
                estado, detalle = agregar_ingrediente(page, fila)
            except Exception as e:
                log(f"[ERROR] Fila {i} fallo con una excepcion inesperada: {e}")
                try:
                    page.screenshot(path=ruta_captura(f"error_excepcion_fila_{i}_{int(time.time())}.png"))
                except Exception:
                    pass
                estado, detalle = "error", f"excepcion inesperada: {e}"

            resultados.append({
                "fila": i,
                "ingrediente": fila.get("ingrediente"),
                "estado": estado,
                "detalle": detalle,
                "segundos": round(time.time() - inicio, 1),
            })
            log(resultados[-1])

            if estado == "omitida":
                # Rechazo conocido del dato: se registra y se sigue con la
                # fila siguiente, sin tumbar el resto del lote.
                omitidas.append((fila.get("ingrediente"), detalle))
                time.sleep(1.0)
                continue

            if estado != "ok":
                ingrediente_fallido = fila.get("ingrediente")
                # No seguimos con las demas filas: si una no se pudo
                # diligenciar/guardar correctamente, es mejor parar aqui y
                # que alguien revise que paso, en vez de arriesgarse a dejar
                # pasar errores silenciosos en un tramite ante un ente
                # regulador. Dejamos el navegador tal cual quedo (no
                # cerramos el modal ni el browser) para poder inspeccionarlo.
                log(f"\n[DETENIDO] La fila {i} ('{fila.get('ingrediente')}') no se pudo completar.")
                log("El proceso se detuvo aqui a proposito -- revisa la ventana de Chrome (puede haber quedado")
                log("el formulario abierto con un error) y, si se genero, la captura error_*.png en la carpeta:")
                log(f"  {CARPETA_CAPTURAS}")
                log("Corrige el Excel o el dato que fallo y vuelve a correr el programa (las filas ya guardadas no se repiten dos veces si las quitas del Excel).")
                mostrar_popup(
                    "warning",
                    "Automatizacion INVIMA",
                    f"El proceso se detuvo en la fila {i + 1} ('{fila.get('ingrediente')}').\n\n"
                    "Revisa la ventana de Chrome y el detalle en esta ventana antes de volver a intentarlo.",
                )
                break

            time.sleep(1.5 + (i % 2))  # pausa variable
        else:
            browser.close()

    exitosos = sum(1 for r in resultados if r["estado"] == "ok")
    log(f"\nResumen: {exitosos} de {len(registros)} ingredientes agregados")

    if omitidas:
        log(f"\n{len(omitidas)} ingrediente(s) NO se cargaron porque INVIMA los rechazo:")
        for nombre, motivo in omitidas:
            log(f"  - {nombre}: {motivo}")
        log("Estos no quedaron en el formulario. Revisalos y, si hace falta, cargalos aparte.")

    duracion_batch = round(time.time() - inicio_batch, 1)
    reportar_uso(len(resultados), exitosos, duracion_batch, ingrediente_fallido)

    resumen = f"Proceso terminado.\n\nAgregados: {exitosos} de {len(registros)}."
    if omitidas:
        detalle = "\n".join(f"  - {n}: {m}" for n, m in omitidas[:15])
        if len(omitidas) > 15:
            detalle += f"\n  ... y {len(omitidas) - 15} mas (ver la lista completa en la ventana)."
        resumen += (f"\n\n{len(omitidas)} NO se cargaron porque INVIMA los rechazo:\n{detalle}")
    mostrar_popup("warning" if omitidas else "info", "Automatizacion INVIMA", resumen)
