import pandas as pd
from motor_2 import calculate
from motor_financiero import simular_financiero

AREA = 2.1
demanda = pd.read_csv('demanda_2026.csv', index_col=0, parse_dates=True)

un_panel = calculate(25.65, -100.31, 540, "Etc/GMT+6", 25, 180, AREA, 0.20, 0.8)

resultados = []
for paneles in range(0, 601, 25):
    solar = un_panel[['potencia_generada']] * paneles
    for pilas in range(0, 6):
        for fraccion in (0, 0.5, 1):
         reserva = pilas * 100 * fraccion
         r = simular_financiero(
            solar, demanda, paneles, AREA, 
            costo_panel_m2=1000, costo_pila=500000, cant_pilas=pilas, 
            cap_respaldo_max_kwh=reserva, costo_no_suministrada=100
         )
         resultados.append({ 
            "solar": "paneles": paneles, 
            "pilas": pilas, "fraccion": fraccion, 
            "reserva": reserva, "J": r["j_objetivo"], 
            "no_suministrada_kwh": r["no_suministrada_kwh"]
            })
tabla = pd.DataFrame(resultados)
mejor = tabla.loc[tabla['J'].idxmin()]
tabla.to_csv("resultados_barrido.csv", index=False)
print(mejor)