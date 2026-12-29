#!/bin/zsh
# Doble clic: prende el bot con dinero ficticio (Alpaca Paper). Se apaga con Ctrl+C. Si ya hay uno prendido, no arranca otro.
cd "${0:A:h}" || exit 1

caffeinate -i -w $$ &!  # la Mac no se duerme sola mientras esta ventana trabaja
python3 -m lab bot
echo "\nYa podés cerrar esta ventana."
