import pandas as pd
import motor_financiero
from motor_2 import calculate

AREA = 2.1
demanda = pd.read_csv("demanda_2026.csv", index_col=0, parse_dates=True)
un_panel = calculate(25.65, -100.31, 540, "Etc/GMT+6", 25, 180, AREA, 0.20, 0.8)

filas = []
for semilla in range(20):
    motor_financiero.SEED_APAGONES = semilla
    for paneles in (225, 250, 300):
        solar = un_panel[['potencia_generada']] * paneles
        for fraccion in (0, 0.5, 1):
            reserva = 2 * 100 * fraccion
            r = motor_financiero.simular_financiero(solar, demanda, paneles, AREA, costo_panel_m2=1000, costo_pila=500000, 
                                                    cant_pilas=2, cap_respaldo_max_kwh=reserva, costo_no_suministrada=100
                                                    )
            filas.append({ "semilla": semilla, 
                          "paneles": paneles, "fraccion": fraccion, 
                          "J": r["j_objetivo"], 
                          "no_suministrada_kwh": r["no_suministrada_kwh"] 
                          })

tabla = pd.DataFrame(filas)
print(tabla.groupby(["paneles", "fraccion"])[["J", 
"no_suministrada_kwh"]].agg(["mean", "max"]))