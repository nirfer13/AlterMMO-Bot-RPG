# Więź towarzysza · Discord RPG AlterMMO

Podłącz poświatę więzi do istniejącego renderera kart. Jedna nakładka dla danego poziomu działa na zwykłych, Shiny, Ultra Shiny i mitycznych towarzyszach. Kot ze Złotym relikwiarzem jest przykładem. Pliki gry wskazuje `wiez.json`, a gotowe warstwy znajdują się w `nakladki/`.

## Wygląd trzech poziomów

| Poziom | Nazwa | Co pojawia się na karcie |
| --- | --- | --- |
| 0 | Brak więzi | Sama karta z jej dotychczasowymi kosmetykami. Tę wartość przyjmij dla starszych egzemplarzy bez zapisanego poziomu więzi. |
| I | Zaufanie | Wypłowiały, pudrowy róż na środkowej połowie dolnej krawędzi. Jasny rdzeń smugi pomaga rozpoznać ją na miniaturze. |
| II | Przywiązanie | Mocniejszy róż na całym dole, sięgający do połowy obu boków. Światło łagodnie nabiera jasności i przygasa. |
| III | Nierozerwalna więź | Nasycony róż na całym obwodzie. Miękka łuna rozchodzi się do środka karty. Co 6,4 s widać dwa uderzenia serca. |

## Jak złożyć kartę

1. Pobierz poziom więzi gracza z danym egzemplarzem towarzysza. Dla poziomów I–III wybierz jedną nakładkę z odpowiedniego wpisu w `levels`.
2. Rozciągnij całą przezroczystą warstwę na pełną szerokość i wysokość obrazu. Jej początek to lewy górny róg płótna. Współrzędne są wspólne dla wszystkich portretów i ramek.
3. Składaj od spodu w kolejności **towarzysz → holo → ramka → więź → pieczęć**. Użyj zwykłej kompozycji alfa (`source-over`). Dla animowanej odmiany ramki jej APNG zajmuje miejsce warstwy ramki.
4. Do nieruchomego portretu użyj PNG RGBA **1024 × 1024**. Do ruchomej karty użyj APNG RGBA **512 × 512**. Nakładka może animować także kartę z nieruchomym portretem. Środek każdej nakładki jest przezroczysty.
5. Wszystkie trzy APNG mają **128 klatek po 50 ms** i nieskończoną pętlę **6400 ms**. Indeks od zera oblicz jako `(czas_ms % 6400) // 50`. W tym samym czasie dobierz klatki peta, holo i ramki zgodnie z czasami zapisanymi w ich plikach. Przy eksporcie do GIF najpierw złóż cały obraz RGBA, a na końcu utwórz paletę wynikowej karty.

Nazwy plików i parametry techniczne są w `wiez.json`. Statyczne PNG pokazują spokojną fazę cyklu przy 3800 ms. Dwa szczyty pulsu pełnej więzi przypadają w pobliżu 1380 i 1820 ms.

## Propozycja progresji i bonusów

Celem jest pełna więź po około miesiącu półaktywnej gry. Poniższe wartości są propozycją do balansu. Renderer przyjmuje ostateczny poziom w zakresie 0–3 niezależnie od progów ustalonych w grze.

| Poziom | Wspólne dni gry łącznie | Łączna premia do aktualnych statystyk towarzysza |
| --- | ---: | ---: |
| 0 | 0 | 0% |
| I | 3 | +3% |
| II | 9 | +6% |
| III | 18 | +10% |

W tej wersji pierwsza ukończona walka, wyprawa lub sesja treningowa z danym towarzyszem zalicza jeden wspólny dzień. Dla tej samej pary gracz–egzemplarz zalicz najwyżej jeden dzień w danej dobie gry, także przy równoczesnych zdarzeniach lub ponownym przetworzeniu wyniku. Postęp jest przypisany do konkretnego egzemplarza i przechodzi z nim przez ewolucję. Przerwy w grze zachowują licznik. Przy 4–5 dniach gry tygodniowo 18 zaliczonych dni przypada po około 25–32 dniach kalendarzowych.

Użyj mnożnika najwyższego osiągniętego progu. Oblicz premię od aktualnej wartości statystyki peta przed uwzględnieniem więzi. Przykładowo 20% szansy na krytyk przy pełnej więzi daje **22%** (`20% × 1,10`). Ponowny odczyt lub przeliczenie statystyki powinny dawać ten sam wynik. Progi i mnożniki są zgrupowane w `progression_proposal` w pliku JSON.

## Szybkie sprawdzenie

- `podglad/trzy-poziomy.png` pokazuje jednocześnie trzy stopnie więzi na tej samej karcie.
- `podglad/trzy-poziomy.mp4` pokazuje jeden pełny cykl z działającym holo i pieczęcią Arcyłowcy.
- `podglad/wzory-ramek.jpg` pokazuje pełną więź na 13 ramkach z trzech pul i na dodatkowej karcie Pustki bez ramki.
- `podglad/wszystkie-ramki.mp4` zestawia trzy poziomy na wszystkich ramkach, w tym na 11 wariantach animowanych. Nagranie pokazuje docelową wersję efektu.

Do własnej próby wystarczą Python i Pillow. Rozpakuj ZIP i z jego katalogu uruchom poniższe polecenie. Dwa pliki wejściowe są w paczce. Zobaczysz pełną więź podczas pierwszego uderzenia pulsu.

```sh
python przyklad/zloz_karte.py przyklad/karta-przed-wiezia.png wynik.png --poziom 3 --czas-ms 1400 --pieczec przyklad/pieczec.png
```

Argument `--czas-ms` wybiera klatkę APNG. Pominięcie go wybiera statyczne PNG. Funkcja `zloz_karte` w przykładzie przyjmuje już otwarte obrazy. Przy składaniu kolejnych klatek tego samego peta można wykorzystać ten sam otwarty dekoder nakładki.

## Źródło efektu

`zrodlo/wiez.cjs` zawiera palety, zasięg na krawędzi i rytm pulsu użyte w podglądzie. Gotowe PNG i APNG wystarczą do integracji. Do ponownego wygenerowania plików można użyć Node.js z zależnościami zapisanymi w `zrodlo/package.json`. Eksporter APNG zapisuje pełne wartości RGBA zmienionych pikseli każdej klatki.

```sh
npm install --prefix zrodlo
npm --prefix zrodlo run eksportuj
```

