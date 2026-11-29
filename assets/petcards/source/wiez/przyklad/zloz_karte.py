"""Złożenie jednej klatki karty z gotową nakładką więzi. Wymaga Pillow."""

import argparse
import json
from contextlib import ExitStack
from pathlib import Path

from PIL import Image

KATALOG = Path(__file__).resolve().parents[1]
USTAWIENIA = json.loads((KATALOG / "wiez.json").read_text(encoding="utf-8"))
POZIOMY = {poziom["level"]: poziom for poziom in USTAWIENIA["levels"]}


def plik_wiezi(poziom, animowana):
    """Zwraca ścieżkę do źródła RGBA, a dla poziomu 0 zwraca None."""
    pole = "animated_apng" if animowana else "static_png"
    sciezka = POZIOMY[poziom][pole]
    return KATALOG / sciezka if sciezka else None


def warstwa(obraz, rozmiar):
    klatka = obraz.convert("RGBA")
    if klatka.size == rozmiar:
        return klatka
    return klatka.resize(rozmiar, Image.Resampling.LANCZOS)


def zloz_karte(karta_po_ramce, nakladka=None, czas_ms=0, pieczec=None):
    """Przyjmuje klatkę po dodaniu holo i ramki. Pieczęć trafia na wierzch."""
    wynik = karta_po_ramce.convert("RGBA")
    if nakladka is not None:
        if getattr(nakladka, "is_animated", False):
            parametry = USTAWIENIA["render"]
            numer = (czas_ms % parametry["cycle_ms"]) // parametry["frame_duration_ms"]
            nakladka.seek(numer)
        wynik.alpha_composite(warstwa(nakladka, wynik.size))
    if pieczec is not None:
        wynik.alpha_composite(warstwa(pieczec, wynik.size))
    return wynik


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("karta", type=Path, help="Portret z ewentualnym holo i ramką.")
    parser.add_argument("wynik", type=Path, help="Docelowy plik PNG.")
    parser.add_argument("--poziom", type=int, choices=sorted(POZIOMY), required=True)
    parser.add_argument("--czas-ms", type=int, help="Czas animacji w ms. Domyślnie używa statycznego PNG.")
    parser.add_argument("--pieczec", type=Path, help="Opcjonalna przezroczysta pieczęć.")
    args = parser.parse_args()
    if args.wynik.suffix.lower() != ".png":
        parser.error("Plik wynikowy powinien mieć rozszerzenie .png.")
    if args.czas_ms is not None and args.czas_ms < 0:
        parser.error("Czas powinien być równy 0 lub większy.")
    sciezka = plik_wiezi(args.poziom, args.czas_ms is not None)
    wejscia = [p.resolve() for p in (args.karta, args.pieczec, sciezka) if p is not None]
    if args.wynik.resolve() in wejscia:
        parser.error("Wybierz osobny plik wynikowy.")
    with ExitStack() as pliki:
        karta = pliki.enter_context(Image.open(args.karta))
        nakladka = pliki.enter_context(Image.open(sciezka)) if sciezka else None
        pieczec = pliki.enter_context(Image.open(args.pieczec)) if args.pieczec else None
        wynik = zloz_karte(karta, nakladka, args.czas_ms or 0, pieczec)
        wynik.save(args.wynik, format="PNG")


if __name__ == "__main__":
    main()

