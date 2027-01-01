"""Kardashev-I — Motor financiero / operativo.

Versión limpia e importable de la lógica de `simulacion_1.py`:
 - sin `input()` ni `print()` (no es interactivo)
 - recibe la generación solar y la demanda ya en memoria (DataFrames)
 - devuelve resultados estructurados para la UI (KPIs, recibos, recomendaciones)

`simulacion_1.py` se conserva intacto como script de consola de referencia.
"""
import random

import numpy as np
import pandas as pd

# ───────────────────────── Constantes económicas FIJAS ─────────────────────────
# Tarifa CFE GDMTH (MXN). Energía integrada por horario y cargos por demanda de
# referencia para 2026 (Monterrey / Golfo Norte). Editables en Modo Avanzado.
PRECIO_BASE = 0.8969          # MXN/kWh en horario Base (madrugada)
PRECIO_INTERMEDIO = 1.3806    # MXN/kWh en horario Intermedio (día)
PRECIO_PUNTA = 1.4964         # MXN/kWh en horario Punta (tarde-noche)
CARGO_CAPACIDAD = 358.41      # MXN por kW de demanda en punta (generación/capacidad)
CARGO_DISTRIBUCION = 90.01    # MXN por kW de demanda máxima (distribución de red)

# Parámetros financieros fijos (modelo de simulacion_1.py)
# Factor de valor presente de los ahorros a lo largo del horizonte del proyecto.
HORIZONTE_ANIOS = 10
_FACTOR_VP_AHORROS = (
    HORIZONTE_ANIOS * ((1 + 0.0426) ** 6 / (1 + 0.007) ** 6) / (1 + 0.0411) ** 7
)

# Tasas por defecto para el modelo de valor presente configurable (Modo Avanzado).
TASA_INFLACION_DEFAULT = 0.0426   # crecimiento anual del ahorro (precio energía)
TASA_DESCUENTO_DEFAULT = 0.0411   # tasa de descuento del proyecto


def factor_vp_ahorros(inflacion, descuento, horizonte=HORIZONTE_ANIOS):
    """Factor de VP de una anualidad creciente (ahorro que crece con inflación).

    Multiplica el ahorro anual del primer año para obtener el valor presente
    de todo el flujo a lo largo del horizonte:
        Σ_{t=1..N} (1+g)^(t-1) / (1+r)^t
    """
    return sum((1 + inflacion) ** (t - 1) / (1 + descuento) ** t
               for t in range(1, int(horizonte) + 1))

# Eficiencias y degradación de baterías
EFICIENCIA_CARGA = 0.95
EFICIENCIA_DESCARGA = 0.95
DEGRADACION_DIARIA = 0.0001

CAP_PILA_KWH = 100            # capacidad por pila (kWh) para dimensionar el banco diario

SEED_APAGONES = 42            # reproducibilidad de los apagones simulados


def asignar_tarifa_gdmth(fecha):
    """Clasifica un timestamp en periodo CFE (Base / Intermedio / Punta)."""
    hora = fecha.hour
    dia_semana = fecha.weekday()

    if dia_semana < 5:  # Lunes a Viernes
        if 18 <= hora < 22:
            return 'Punta'
        elif 0 <= hora < 6:
            return 'Base'
        else:
            return 'Intermedio'
    else:  # Fines de semana
        if 0 <= hora < 7:
            return 'Base'
        else:
            return 'Intermedio'


def _factor_potencia_efecto(fp):
    """Porcentaje de penalización/bonificación CFE según el factor de potencia."""
    if fp < 0.90:
        return (3 / 7) * ((0.90 / fp) - 1)
    return -(1 / 4) * (1 - (0.90 / fp))


def _costo_mensual_cfe(tarifa, mes, kwh_mes, e_base, e_int, e_punta,
                       dem_max, dem_punta, p_base, p_int, p_punta, c_cap, c_dist):
    """Costo CFE del mes según la **forma de cobrar** de la tarifa elegida.

    Devuelve ``(subtotal, cargo_fijo, aplica_fp)``:
     - **Doméstica (tiered):** energía por bloques mensuales del mes (verano /
       fuera de verano), SIN cargo por demanda (kW) ni horarios. No aplica FP.
     - **DAC (flat doméstica):** energía plana, sin demanda ni horarios.
     - **GDMTO (flat comercial):** energía plana + cargo por demanda máxima (kW).
     - **GDMTH (horaria):** energía por periodo + cargos por demanda
       (punta y máxima). Aplica penalización por factor de potencia.

    El cargo fijo mensual se devuelve aparte para no someterlo a la
    penalización por factor de potencia (que CFE aplica solo a energía+demanda).
    """
    cargo_fijo = tarifa.get("cargo_fijo", 0.0)
    tipo = tarifa.get("tipo", "gdmth")
    if tipo == "tiered":
        import tarifas_cfe
        bloques = tarifas_cfe._bloques_para_mes(tarifa, mes)
        return tarifas_cfe._costo_bloques(kwh_mes, bloques), cargo_fijo, False
    if tipo == "flat":
        es_mt = tarifa.get("familia") == "comercial"
        demanda = dem_max * c_dist if es_mt else 0.0
        return kwh_mes * tarifa["precio_kwh"] + demanda, cargo_fijo, es_mt
    # tou / gdmth (horaria): energía por periodo + cargos por demanda.
    energia = e_base * p_base + e_int * p_int + e_punta * p_punta
    demanda = dem_punta * c_cap + dem_max * c_dist
    return energia + demanda, cargo_fijo, True


def _operar_banco_unico(pot, dem, kvarh, periodos, apagones,
                        capacidad_kwh, reserva_kwh):
    """Opera un banco de capacidad FIJA, compartido entre respaldo y uso diario.

    Hay un solo estado de carga, así que la energía guardada nunca supera la
    capacidad comprada. ``reserva_kwh`` es la parte que se aparta para apagones:
    el uso diario (descarga en Punta) no baja de ese nivel; un apagón sí puede
    usar todo el banco. La carga se conserva de un día a otro.

    Returns
    -------
    dict con listas por bloque de 15 min (``compra``, ``reactiva``,
    ``desperdicio``, ``no_suministrada``, en kWh / kVArh) y ``descarga_total``.
    """
    capacidad = float(capacidad_kwh)
    reserva = min(float(reserva_kwh or 0), capacidad)
    soc = reserva   # el año inicia con la reserva cargada

    compra, reactiva, desperdicio, no_suministrada = [], [], [], []
    descarga_total = 0.0

    for i in range(len(dem)):
        if i > 0 and i % 96 == 0:
            capacidad *= (1 - DEGRADACION_DIARIA)
            reserva = min(reserva, capacidad)
            soc = min(soc, capacidad)

        solar_kwh = pot[i] / 1000 * 0.25
        faltante = max(0.0, dem[i] - solar_kwh)
        sobrante = max(0.0, solar_kwh - dem[i])

        # El excedente solar carga el banco; lo que no cabe se desperdicia.
        carga = min(sobrante * EFICIENCIA_CARGA, max(0.0, capacidad - soc))
        soc += carga
        desperdicio.append(max(0.0, sobrante - carga / EFICIENCIA_CARGA))

        # Un apagón puede vaciar el banco; en Punta se respeta la reserva.
        if apagones[i]:
            disponible = soc
        elif periodos[i] == 'Punta':
            disponible = max(0.0, soc - reserva)
        else:
            disponible = 0.0
        entregado = min(faltante, disponible * EFICIENCIA_DESCARGA)
        soc -= entregado / EFICIENCIA_DESCARGA
        descarga_total += entregado / EFICIENCIA_DESCARGA
        faltante -= entregado

        # Sin red, lo que falta no se compra: es energía no suministrada.
        compra.append(0.0 if apagones[i] else faltante)
        no_suministrada.append(faltante if apagones[i] else 0.0)
        reactiva.append(0.0 if apagones[i] else kvarh[i])

    return {
        'compra': compra,
        'reactiva': reactiva,
        'desperdicio': desperdicio,
        'no_suministrada': no_suministrada,
        'descarga_total': descarga_total,
    }


def simular_financiero(df_solar, df_demanda, num_paneles, area,
                       costo_panel_m2, costo_pila,
                       cap_respaldo_max_kwh=500, num_apagones=30,
                       duracion_horas_apagon=1.5,
                       precio_base=None, precio_intermedio=None, precio_punta=None,
                       cargo_capacidad=None, cargo_distribucion=None,
                       tasa_inflacion=None, tasa_descuento=None,
                       horizonte=HORIZONTE_ANIOS, tarifa_id=None,
                       cant_pilas=None, costo_no_suministrada=0.0):
    """Simula la operación del sistema FV+baterías y evalúa el proyecto.

    Parameters
    ----------
    df_solar : DataFrame
        Índice 15-min tz-naive. Requiere la columna ``potencia_generada`` (W).
    df_demanda : DataFrame
        Índice 15-min tz-naive. Requiere ``Energia_kWh`` y ``Energia_kVArh``.
    num_paneles, area : int, float
        Para el costo de paneles (área total = num_paneles * area).
    costo_panel_m2, costo_pila : float
        Supuestos económicos editables (MXN).
    cant_pilas : int, optional
        Número de pilas de ``CAP_PILA_KWH``. Si es ``None`` (default), el banco
        se dimensiona automáticamente, como siempre. Si se da, se simula ESE
        banco: respaldo y uso diario comparten su capacidad, y
        ``cap_respaldo_max_kwh`` es la parte reservada para apagones.
    costo_no_suministrada : float
        Costo (MXN/kWh) de la demanda no atendida durante apagones. Solo se
        usa junto con ``cant_pilas``.

    Returns
    -------
    dict con KPIs, DataFrames de recibos, resumen mensual y recomendaciones.
    """
    banco_fijo = cant_pilas is not None
    if banco_fijo and (cant_pilas < 0 or int(cant_pilas) != cant_pilas):
        raise ValueError("cant_pilas debe ser un entero mayor o igual a 0.")

    # ── Tarifa CFE seleccionada: define la FORMA DE COBRAR del recibo ──
    # Si no se da (o no existe), se usa el comportamiento histórico GDMTH horario
    # con cargos por demanda, para no romper a quienes llamen sin tarifa.
    tarifa_sel = {"tipo": "gdmth", "familia": "comercial", "cargo_fijo": 0.0}
    if tarifa_id is not None:
        import tarifas_cfe
        tarifa_sel = tarifas_cfe.TARIFAS.get(tarifa_id, tarifa_sel)

    # ── Tarifas e inflación: usar los valores dados o los defaults fijos ──
    p_base = PRECIO_BASE if precio_base is None else float(precio_base)
    p_int = PRECIO_INTERMEDIO if precio_intermedio is None else float(precio_intermedio)
    p_punta = PRECIO_PUNTA if precio_punta is None else float(precio_punta)
    c_cap = CARGO_CAPACIDAD if cargo_capacidad is None else float(cargo_capacidad)
    c_dist = CARGO_DISTRIBUCION if cargo_distribucion is None else float(cargo_distribucion)

    # Tasas para el modelo de valor presente (anualidad creciente). Si no se
    # dan, se usan los defaults — así el VPN y la gráfica de payback son
    # siempre consistentes (la curva acumulada termina exactamente en el VPN).
    inflacion = TASA_INFLACION_DEFAULT if tasa_inflacion is None else float(tasa_inflacion)
    descuento = TASA_DESCUENTO_DEFAULT if tasa_descuento is None else float(tasa_descuento)

    # ── Combinar solar + demanda sobre el índice común (15 min, año completo) ──
    df = df_solar.copy()
    if df.index.tz is not None:
        df.index = df.index.tz_localize(None)
    df = df.join(df_demanda, how='inner')

    if len(df) == 0:
        raise ValueError(
            "El cruce solar↔demanda quedó vacío. Verifica que el CSV use el "
            "año 2026 con resolución de 15 minutos.")

    n_total = len(df)
    n_esperado = len(df_solar)
    if n_total < 0.9 * n_esperado:
        # Cruce parcial: avisamos pero seguimos (se reporta en recomendaciones).
        cobertura = n_total / n_esperado * 100
    else:
        cobertura = 100.0

    # ── Apagones reproducibles ──
    periodos_por_apagon = max(1, int(duracion_horas_apagon * 4))
    df['apagon'] = False
    rng = random.Random(SEED_APAGONES)
    if n_total - periodos_por_apagon > 0:
        n_ap = min(num_apagones, n_total - periodos_por_apagon)
        inicios = rng.sample(range(0, n_total - periodos_por_apagon), n_ap)
        col_apagon = df.columns.get_loc('apagon')
        for inicio in inicios:
            df.iloc[inicio:inicio + periodos_por_apagon, col_apagon] = True

    df['periodo_cfe'] = df.index.map(asignar_tarifa_gdmth)

    # ── Dimensionar el banco unificando consumo Punta + respaldo de apagones ──
    # El banco se dimensiona por el mayor de tres requisitos:
    #   1) sizing_punta:    peor día de consumo en horario Punta (kWh)
    #   2) energia_apagon:  energía para sostener la demanda pico durante un apagón
    #                       (potencia pico [kW] × duración del apagón [h])
    #   3) cap_respaldo:    capacidad de respaldo configurada por el usuario
    # Nota: el NÚMERO de apagones no dimensiona la batería (un solo evento manda);
    #       sí afecta la operación y por tanto el ahorro.
    #
    # El sistema puede ser SIN BATERÍAS: si el usuario pone respaldo = 0 y
    # apagones = 0, no se dimensiona ningún banco (autoconsumo directo, 0 pilas).
    quiere_bateria = (cap_respaldo_max_kwh and cap_respaldo_max_kwh > 0) or \
                     (num_apagones and num_apagones > 0)

    df_punta = df[df['periodo_cfe'] == 'Punta']
    consumo_punta_por_dia = df_punta.groupby(df_punta.index.date)['Energia_kWh'].sum()
    sizing_punta = consumo_punta_por_dia.max() if len(consumo_punta_por_dia) > 0 else 1000

    demanda_pico_kw = df['Energia_kWh'].max() * 4   # kWh/15min → kW
    energia_apagon = demanda_pico_kw * duracion_horas_apagon

    if banco_fijo:
        sizing_diario_requerido = int(cant_pilas) * CAP_PILA_KWH
    elif quiere_bateria:
        sizing_diario_requerido = max(sizing_punta, energia_apagon, cap_respaldo_max_kwh)
    else:
        sizing_diario_requerido = 0
    cap_diaria_virtual_max = sizing_diario_requerido

    # ── Estado inicial de baterías ──
    soc_respaldo = cap_respaldo_max_kwh
    soc_diario = 0
    cap_respaldo = cap_respaldo_max_kwh  # se degrada día a día

    compra_kwh_red_lista = []
    potencia_kw_red_lista = []
    reactive_kvarh_lista = []
    energia_desperdiciada_lista = []
    descarga_total_kwh = 0.0   # throughput de descarga del banco (para ciclos)

    pot = df['potencia_generada'].values
    kvarh = df['Energia_kVArh'].values
    dem = df['Energia_kWh'].values
    periodos = df['periodo_cfe'].values
    apagones = df['apagon'].values

    no_suministrada_sis = no_suministrada_base = 0.0
    if banco_fijo:
        op = _operar_banco_unico(pot.tolist(), dem.tolist(), kvarh.tolist(),
                                 periodos.tolist(), apagones.tolist(),
                                 sizing_diario_requerido, cap_respaldo_max_kwh)
        compra_kwh_red_lista = op['compra']
        potencia_kw_red_lista = [c / 0.25 for c in op['compra']]
        reactive_kvarh_lista = op['reactiva']
        energia_desperdiciada_lista = op['desperdicio']
        descarga_total_kwh = op['descarga_total']
        no_suministrada_sis = sum(op['no_suministrada'])
        no_suministrada_base = float(dem[apagones].sum())
    else:
        # ── Bucle de operación quinceminutal (estrategia autoconsumo puro) ──
        for i in range(n_total):
            if i > 0 and i % 96 == 0:
                cap_respaldo *= (1 - DEGRADACION_DIARIA)
                soc_diario = 0  # reinicio de medianoche

            solar_kw = pot[i] / 1000
            reactive_kvarh = kvarh[i]
            tarifa = periodos[i]
            apagon = apagones[i]

            solar_kwh = solar_kw * 0.25
            demanda_kwh = dem[i]
            compra_red_kwh = 0
            desperdicio_bloque_kwh = 0

            if apagon:
                if solar_kwh >= demanda_kwh:
                    sobrante = solar_kwh - demanda_kwh
                    espacio_respaldo = max(0, cap_respaldo - soc_respaldo)
                    carga_real = min(sobrante * EFICIENCIA_CARGA, espacio_respaldo)
                    soc_respaldo += carga_real
                    sobrante_neto = sobrante - (carga_real / EFICIENCIA_CARGA)
                    desperdicio_bloque_kwh = max(0, sobrante_neto)
                else:
                    deficit = demanda_kwh - solar_kwh
                    descarga = deficit / EFICIENCIA_DESCARGA
                    prev_soc = soc_respaldo
                    soc_respaldo = max(0, soc_respaldo - descarga)
                    descarga_total_kwh += (prev_soc - soc_respaldo)
                compra_red_kwh = 0
                reactive_kvarh = 0
            else:
                # P1: autoconsumo instantáneo
                energia_faltante_planta = max(0, demanda_kwh - solar_kwh)
                solar_sobrante = max(0, solar_kwh - demanda_kwh)

                if solar_sobrante > 0:
                    # P2: rellenar respaldo de apagones
                    if soc_respaldo < cap_respaldo:
                        espacio_respaldo = cap_respaldo - soc_respaldo
                        carga_respaldo = min(solar_sobrante * EFICIENCIA_CARGA, espacio_respaldo)
                        soc_respaldo += carga_respaldo
                        solar_sobrante -= (carga_respaldo / EFICIENCIA_CARGA)

                    # P3: rellenar banco diario
                    if solar_sobrante > 0:
                        espacio_diario = max(0, cap_diaria_virtual_max - soc_diario)
                        carga_diaria_real = min(solar_sobrante * EFICIENCIA_CARGA, espacio_diario)
                        soc_diario += carga_diaria_real
                        solar_sobrante -= (carga_diaria_real / EFICIENCIA_CARGA)

                    # P4: curtailment
                    desperdicio_bloque_kwh = max(0, solar_sobrante)

                compra_red_kwh = energia_faltante_planta

                # Descarga del banco diario en tarifa Punta
                if tarifa == 'Punta' and compra_red_kwh > 0:
                    descarga_real = min(compra_red_kwh, soc_diario * EFICIENCIA_DESCARGA)
                    soc_diario -= (descarga_real / EFICIENCIA_DESCARGA)
                    descarga_total_kwh += (descarga_real / EFICIENCIA_DESCARGA)
                    compra_red_kwh -= descarga_real

            compra_kwh_red_lista.append(compra_red_kwh)
            potencia_kw_red_lista.append(compra_red_kwh / 0.25)
            reactive_kvarh_lista.append(reactive_kvarh)
            energia_desperdiciada_lista.append(desperdicio_bloque_kwh)

    df['compra_red_kwh'] = compra_kwh_red_lista
    df['potencia_red_kw'] = potencia_kw_red_lista
    df['reactive_red_kvarh'] = reactive_kvarh_lista
    df['energia_desperdiciada_kwh'] = energia_desperdiciada_lista

    # Consumo del recibo base (sin sistema). Con banco fijo, durante un apagón la
    # planta tampoco le compra a CFE: si no, los apagones contarían como ahorro.
    df['base_kwh'] = df['Energia_kWh']
    df['base_kvarh'] = df['Energia_kVArh']
    if banco_fijo:
        df.loc[df['apagon'], ['base_kwh', 'base_kvarh']] = 0.0
    df['potencia_original_kw'] = df['base_kwh'] / 0.25

    # ── Recibos mensuales: con sistema vs base ──
    recibo_sis = []
    recibo_base = []
    energia_mensual = []

    for mes, df_mes in df.groupby(df.index.month):
        # --- Con sistema FV ---
        e_base = df_mes[df_mes['periodo_cfe'] == 'Base']['compra_red_kwh'].sum()
        e_int = df_mes[df_mes['periodo_cfe'] == 'Intermedio']['compra_red_kwh'].sum()
        e_punta = df_mes[df_mes['periodo_cfe'] == 'Punta']['compra_red_kwh'].sum()

        dem_max = df_mes['potencia_red_kw'].max()
        dem_punta = df_mes[df_mes['periodo_cfe'] == 'Punta']['potencia_red_kw'].max()
        if pd.isna(dem_punta):
            dem_punta = 0

        kwh_mes = df_mes['compra_red_kwh'].sum()
        subtotal, cargo_fijo, aplica_fp = _costo_mensual_cfe(
            tarifa_sel, mes, kwh_mes, e_base, e_int, e_punta,
            dem_max, dem_punta, p_base, p_int, p_punta, c_cap, c_dist)

        kvarh_mes = df_mes['reactive_red_kvarh'].sum()
        fp = (kwh_mes / np.sqrt(kwh_mes ** 2 + kvarh_mes ** 2)
              if kwh_mes > 0 else 1.0)
        # El factor de potencia solo penaliza a la media tensión; las domésticas
        # (bloques/DAC) no llevan ese ajuste.
        efecto_fp = subtotal * _factor_potencia_efecto(fp) if aplica_fp else 0.0
        desperdicio_mes = df_mes['energia_desperdiciada_kwh'].sum()

        recibo_sis.append({
            'Mes': mes,
            'Demanda_Punta_kW': round(dem_punta, 1),
            'Demanda_Max_kW': round(dem_max, 1),
            'FP_Mensual': round(fp, 3),
            'Efecto_FP_MXN': round(efecto_fp, 2),
            'Total_CFE_MXN': round(subtotal + efecto_fp + cargo_fijo, 2),
            'Solar_Desechada_kWh': round(desperdicio_mes, 1),
        })

        # --- Base (sin sistema) ---
        eb = df_mes[df_mes['periodo_cfe'] == 'Base']['base_kwh'].sum()
        ei = df_mes[df_mes['periodo_cfe'] == 'Intermedio']['base_kwh'].sum()
        ep = df_mes[df_mes['periodo_cfe'] == 'Punta']['base_kwh'].sum()

        dem_max_b = df_mes['potencia_original_kw'].max()
        dem_punta_b = df_mes[df_mes['periodo_cfe'] == 'Punta']['potencia_original_kw'].max()
        if pd.isna(dem_punta_b):
            dem_punta_b = 0

        kwh_b = df_mes['base_kwh'].sum()
        subtotal_b, cargo_fijo_b, aplica_fp_b = _costo_mensual_cfe(
            tarifa_sel, mes, kwh_b, eb, ei, ep,
            dem_max_b, dem_punta_b, p_base, p_int, p_punta, c_cap, c_dist)

        kvarh_b = df_mes['base_kvarh'].sum()
        fp_b = (kwh_b / np.sqrt(kwh_b ** 2 + kvarh_b ** 2) if kwh_b > 0 else 1.0)
        efecto_fp_b = (subtotal_b * _factor_potencia_efecto(fp_b)
                       if aplica_fp_b else 0.0)

        recibo_base.append({
            'Mes': mes,
            'Demanda_Punta_kW': round(dem_punta_b, 1),
            'Demanda_Max_kW': round(dem_max_b, 1),
            'FP_Mensual': round(fp_b, 3),
            'Efecto_FP_MXN': round(efecto_fp_b, 2),
            'Total_CFE_MXN': round(subtotal_b + efecto_fp_b + cargo_fijo_b, 2),
        })

        # --- Energía mensual (para gráficas) ---
        energia_mensual.append({
            'Mes': mes,
            'Demanda_kWh': round(df_mes['Energia_kWh'].sum(), 1),
            'Solar_Generada_kWh': round(df_mes['potencia_generada'].sum() * 0.25 / 1000, 1),
            'Compra_Red_kWh': round(df_mes['compra_red_kwh'].sum(), 1),
            'Desperdicio_kWh': round(df_mes['energia_desperdiciada_kwh'].sum(), 1),
        })

    df_recibo_sis = pd.DataFrame(recibo_sis)
    df_recibo_base = pd.DataFrame(recibo_base)
    df_energia_mensual = pd.DataFrame(energia_mensual)

    # ── Evaluación económica ──
    # Número de pilas: sigue al dimensionamiento (0 si no se requiere batería).
    cant_pilas = int(np.ceil(sizing_diario_requerido / CAP_PILA_KWH))

    ahorro_anual = (df_recibo_base['Total_CFE_MXN'].sum()
                    - df_recibo_sis['Total_CFE_MXN'].sum())
    if banco_fijo:
        # Valor de la demanda que el sistema sí atiende durante los apagones.
        ahorro_anual += ((no_suministrada_base - no_suministrada_sis)
                         * float(costo_no_suministrada))

    area_total = num_paneles * area
    costo_total_paneles = area_total * costo_panel_m2
    costo_total_pilas = cant_pilas * costo_pila
    capex = costo_total_paneles + costo_total_pilas

    # ── Flujo de caja descontado año a año (para la gráfica de payback) ──
    # El ahorro crece con la inflación y se descuenta a la tasa indicada.
    flujo = []
    acumulado = -capex
    horizonte = max(1, int(horizonte))
    for t in range(1, horizonte + 1):
        ahorro_desc = ahorro_anual * (1 + inflacion) ** (t - 1) / (1 + descuento) ** t
        acumulado += ahorro_desc
        flujo.append({
            'Anio': t,
            'Flujo_Descontado_MXN': round(ahorro_desc, 2),
            'Acumulado_MXN': round(acumulado, 2),
        })
    df_flujo = pd.DataFrame(flujo)

    # VPN = valor presente de los ahorros − inversión (positivo = conviene).
    # Coincide con el último 'Acumulado_MXN' del flujo descontado.
    vp_ahorros = ahorro_anual * factor_vp_ahorros(inflacion, descuento, horizonte)
    npv = vp_ahorros - capex
    # J = función objetiva de costo de simulacion_1 (negativa = conviene)
    j_objetivo = capex - vp_ahorros

    payback_anios = (capex / ahorro_anual) if ahorro_anual > 0 else float('inf')
    roi_pct = (npv / capex * 100) if capex > 0 else 0.0

    # Curtailment
    total_desperdiciada = df['energia_desperdiciada_kwh'].sum()
    total_generada = df['potencia_generada'].sum() * 0.25 / 1000
    pct_desperdicio = (total_desperdiciada / total_generada * 100
                       if total_generada > 0 else 0)
    dinero_tirado = total_desperdiciada * p_int

    recomendaciones = _generar_recomendaciones(
        payback_anios=payback_anios, npv=npv, roi_pct=roi_pct,
        pct_desperdicio=pct_desperdicio, ahorro_anual=ahorro_anual,
        fp_sis=df_recibo_sis['FP_Mensual'].min(),
        sizing=sizing_diario_requerido, cant_pilas=cant_pilas,
        cobertura=cobertura, banco_fijo=banco_fijo,
    )

    return {
        'df_recibo_sis': df_recibo_sis,
        'df_recibo_base': df_recibo_base,
        'df_energia_mensual': df_energia_mensual,
        'df_flujo': df_flujo,
        'sizing_diario_requerido': sizing_diario_requerido,
        'cant_pilas': cant_pilas,
        'ahorro_anual': ahorro_anual,
        'costo_total_paneles': costo_total_paneles,
        'costo_total_pilas': costo_total_pilas,
        'capex': capex,
        'npv': npv,
        'j_objetivo': j_objetivo,
        'payback_anios': payback_anios,
        'roi_pct': roi_pct,
        'total_desperdiciada': total_desperdiciada,
        'total_generada': total_generada,
        'pct_desperdicio': pct_desperdicio,
        'dinero_tirado': dinero_tirado,
        'descarga_total_kwh': descarga_total_kwh,
        # None cuando el banco se dimensiona solo: ese modo no la contabiliza.
        'no_suministrada_kwh': no_suministrada_sis if banco_fijo else None,
        'cobertura': cobertura,
        'recomendaciones': recomendaciones,
    }


def _generar_recomendaciones(payback_anios, npv, roi_pct, pct_desperdicio,
                             ahorro_anual, fp_sis, sizing, cant_pilas, cobertura,
                             banco_fijo=False):
    """Genera recomendaciones de inversión basadas en reglas sobre los KPIs."""
    recs = []

    if cobertura < 99:
        recs.append({
            'tipo': 'alerta',
            'texto': (f"El CSV de demanda solo cubre {cobertura:.0f}% del año 2026. "
                      "Los resultados son parciales; sube una serie completa a 15 min "
                      "para una evaluación confiable."),
        })

    # Rentabilidad global
    if npv > 0 and payback_anios < HORIZONTE_ANIOS:
        recs.append({
            'tipo': 'positivo',
            'texto': (f"Proyecto rentable: VPN positivo (${npv:,.0f}) y recuperación de "
                      f"inversión en {payback_anios:.1f} años, dentro del horizonte de "
                      f"{HORIZONTE_ANIOS} años."),
        })
    elif npv > 0:
        recs.append({
            'tipo': 'neutro',
            'texto': (f"VPN positivo (${npv:,.0f}) pero el payback de {payback_anios:.1f} "
                      "años es largo. Revisa supuestos de costo o tamaño del arreglo."),
        })
    else:
        recs.append({
            'tipo': 'alerta',
            'texto': (f"VPN negativo (${npv:,.0f}): con los costos actuales el proyecto no "
                      "se paga en el horizonte. Reduce CapEx o reconsidera el "
                      "dimensionamiento."),
        })

    # Curtailment
    if pct_desperdicio > 25:
        recs.append({
            'tipo': 'alerta',
            'texto': (f"Curtailment alto ({pct_desperdicio:.1f}% de la generación). El "
                      "arreglo está sobredimensionado frente a la demanda y el "
                      "almacenamiento: considera menos paneles o más capacidad de batería."),
        })
    elif pct_desperdicio > 10:
        recs.append({
            'tipo': 'neutro',
            'texto': (f"Curtailment moderado ({pct_desperdicio:.1f}%). Hay margen para "
                      "aprovechar excedente solar con más almacenamiento diario."),
        })
    else:
        recs.append({
            'tipo': 'positivo',
            'texto': (f"Curtailment bajo ({pct_desperdicio:.1f}%): el arreglo está bien "
                      "ajustado al perfil de consumo."),
        })

    # Factor de potencia
    if fp_sis is not None and fp_sis < 0.90:
        recs.append({
            'tipo': 'alerta',
            'texto': (f"El factor de potencia cae a {fp_sis:.2f} en algún mes (penalización "
                      "CFE). Instalar un banco de capacitores reduciría el recibo."),
        })

    # Banco diario / baterías
    if cant_pilas <= 0:
        recs.append({
            'tipo': 'info',
            'texto': ("Sistema sin baterías (autoconsumo directo): no se dimensionó "
                      "banco. Activa respaldo (kWh) o apagones para incluir "
                      "almacenamiento y arbitraje de tarifa punta."),
        })
    elif banco_fijo:
        recs.append({
            'tipo': 'info',
            'texto': (f"Banco evaluado: {cant_pilas} pila(s) de {CAP_PILA_KWH} kWh "
                      f"({sizing:,.0f} kWh en total)."),
        })
    else:
        recs.append({
            'tipo': 'info',
            'texto': (f"El banco diario requiere {sizing:,.0f} kWh ({cant_pilas} pila(s) de "
                      f"{CAP_PILA_KWH} kWh) para cubrir el peor día de consumo en horario punta."),
        })

    return recs
