# Wiring: Arduino Nano + 3 × Pololu A4988 (MD09B) + stepper motors

```
        A4988 (MD09B), chip side up, POTENTIOMETER AT THE BOTTOM
        ┌─────────────────────┐
   EN  ─┤●                   ●├─ VMOT   motor supply +  (12 V)
   MS1 ─┤●                   ●├─ GND    motor supply −
   MS2 ─┤●      [chip]       ●├─ 2B  ┐ coil 2
   MS3 ─┤●                   ●├─ 2A  ┘
   RST ─┤●──┐                ●├─ 1A  ┐ coil 1
   SLP ─┤●──┘ (jumper)       ●├─ 1B  ┘
   STEP─┤●       [pot]       ●├─ VDD    Nano 5V
   DIR ─┤●                   ●├─ GND    Nano GND
        └─────────────────────┘
```

**Check the orientation before powering:** the pin labels are printed on the *underside* of the board.
Flip it over and confirm that the pin you are feeding 12 V is labelled VMOT. If the board is rotated 180°,
12 V goes into the logic pins and the driver overheats and dies within seconds.
The driver must also straddle the breadboard's center gap.

| Driver pin | X (pan L/R) | Y (pan F/B) | Z (focus) |
|---|---|---|---|
| STEP | D2 | D3 | D4 |
| DIR  | D5 | D6 | D7 |
| EN   | D8 | D8 | D8 (all three share D8) |
| MS1, MS2, MS3 | 5V | 5V | 5V (gives 1/16 microstepping) |
| RST ↔ SLP | wire them to each other on every driver |
| VDD / logic GND | Nano 5V / Nano GND |
| VMOT / GND | 12 V supply + / − with a **100 µF capacitor** across them at each driver (stripe = −) |

The Nano's GND must also connect to the 12 V supply's −, so everything shares one ground.
The Nano itself is powered by the Pi's USB cable. **Never** run the motors from the Nano's 5V.

## The motors
- You need **4-wire (bipolar)** steppers. A 6-wire motor works too: use the 2 end wires of each coil and leave the middle ones unconnected.
  A **5-wire** motor (for example the little blue 28BYJ-48) won't work with an A4988 unless you modify it.
- Find the coil pairs: a multimeter shows a few ohms between the two wires of the same coil, and nothing between different coils.
  Without a meter, touch two wires together and turn the shaft. If it suddenly gets harder to turn, those two wires are one coil.
  Put one pair on 1A/1B and the other on 2A/2B.
- **Never plug or unplug a motor while the 12 V is on.** That can destroy the driver instantly.

## Set the current limit (do this before running motors)
1. Power the Nano (USB) and the 12 V supply, with the motor disconnected.
2. Measure the voltage from the small potentiometer's metal top to GND. This is VREF.
3. Read the tiny resistors next to the chip: `R050`, `R068` or `R100`.
   Target VREF = motor current (A) × 8 × resistance: 0.4 × I for R050, 0.544 × I for R068, 0.8 × I for R100.
   Use about 70 % of the motor's rated current. If you don't know the rating, start at VREF ≈ 0.3 V.
4. Turn the potentiometer with a small screwdriver (clockwise usually raises it). If a motor gets too hot to touch, lower it.

## Bench test (no 3D-printed parts needed)
1. Wire one driver + motor, set its current limit, put a bit of tape on the shaft as a flag.
2. Start the app, open http://localhost:8000, tap ▶. The shaft should turn a little.
3. If it only buzzes or shakes, swap the coil pairs (power off!) or lower the speed slider.
   If it turns the wrong way, set `INVERT` for that axis at the top of `app.py`.
4. Repeat for Y (▲▼) and focus (Focus ▲▼).
