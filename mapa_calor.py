import pandas as pd
import matplotlib.pyplot as plt

tabla = pd.read_csv("resultados_barrido.csv")
sin_reserva = tabla.loc[tabla['fraccion'] == 0]
malla = sin_reserva.pivot(index='pilas', columns='paneles', values='J')
plt.pcolormesh(malla.columns, malla.index, malla / 1e6, cmap='viridis_r')
plt.colorbar(label="J (millones de MXN)")
plt.xlabel("Paneles")
plt.ylabel("Pilas")
plt.show()
