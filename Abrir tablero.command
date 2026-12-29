#!/bin/zsh
# Doble clic: abre el tablero en el navegador. Se cierra con Ctrl+C o cerrando esta ventana; el bot no se entera.
cd "${0:A:h}" || exit 1

if pgrep -qf "streamlit run $PWD/tablero.py" && curl -fs -m 3 -o /dev/null http://127.0.0.1:8501/_stcore/health; then
  echo "El tablero ya estaba abierto: http://127.0.0.1:8501"
  open http://127.0.0.1:8501
else
  echo "Abro el tablero. Dejá esta ventana abierta mientras lo uses."
  python3 -m lab tablero
fi
echo "\nYa podés cerrar esta ventana."
