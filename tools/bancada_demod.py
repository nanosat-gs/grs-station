#!/usr/bin/env python3
"""Bancada offline do demodulador: quantos pacotes sobrevivem, e por quê não.

    grs-sdr-sim (sinal) -> GRSDemodulator (o MESMO da estação) -> busca de
    syncword -> confere os 64 bytes contra o que foi transmitido

Sem ZMQ e sem Docker Compose: o sinal é gerado em processo e entregue ao
demodulador em janelas do mesmo tamanho que ele usa ao vivo. O resultado é
determinístico (semente fixa), então uma correção no DSP pode ser medida
antes e depois com o mesmo número de pacotes, e não no olho.

Por padrão o sinal é o do FS-2 de verdade, e não o mais fácil:

- **4 bytes de preâmbulo** (`--preamble`), o que o Si4463 do TTC 2.0 manda.
  Com os 32 de folga do simulador, um sincronismo de tempo que não trava no
  preâmbulo tem 256 símbolos para acertar por sorte.
- **Cada rajada numa fase de símbolo qualquer** (`--burst-phase random`): o
  silêncio entre rajadas ganha uma fração de símbolo aleatória, como na
  bancada RF (blocos de 8192 amostras) e no ar. Com `fixed`, o ciclo é um
  número inteiro de símbolos e toda rajada chega na fase da anterior — foi
  assim que o M&M, cego no preâmbulo, passou aqui com 100% e perdia 7 a 9%
  dos quadros na bancada.
- **Payload embaralhado com a sequência CCSDS** (`--payload ccsds`), como o
  NGHam faz. Cru, o `00 01 ... 3F` tem 37,5% de uns: a média do
  discriminador fica −0,21 do desvio nominal longe do desvio de verdade, e um
  rastreador de desvio que lembra entre rajadas aprende esse viés (−250 Hz a
  4800 baud). O satélite não tem esse viés.

Uso (dentro da imagem do demodulador, que já tem numpy e scipy):

    docker run --rm -v "${PWD}/tools:/tools" -v "${PWD}/repos/grs-sdr-sim/src:/sim" \\
        -v "${PWD}/repos/grs-demodulator:/app" gs-stationmanager-grs-demodulator \\
        sh -c "PYTHONPATH=/sim:/app python /tools/bancada_demod.py --snr 20 --seconds 40"

Antes e depois de uma mudança no sincronismo de tempo:

    ... python /tools/bancada_demod.py --timing mm
    ... python /tools/bancada_demod.py --timing gardner

Tolerância a erro de sintonia (o que sobra depois da correção de Doppler):

    ... python /tools/bancada_demod.py --baud 1200 --residual 150

O rastreador de desvio do demodulador, o novo (`hold`) contra o de antes:

    ... python /tools/bancada_demod.py --baud 1200 --residual 300 --dc-tracker gate
    ... python /tools/bancada_demod.py --baud 1200 --residual 300 --gap 30 --seconds 600
    # degrau de desvio (ressintonia) aos 20 s: quais rajadas depois dele se perdem
    ... python /tools/bancada_demod.py --baud 1200 --residual 200 --step-at 20 --step-hz -400
    # memória errada: rajadas a +200 Hz, 70 s de silêncio depois da 10ª, e −200 Hz
    ... python /tools/bancada_demod.py --baud 1200 --residual 200 --pause-after 10 \\
            --pause 70 --step-at 40 --step-hz -400 --seconds 100
"""

from __future__ import annotations

import argparse
import sys

import numpy as np

from grs_demodulator.grsdemodulator import GRSDemodulator
from sdr_sim import emitters as em
from sdr_sim.spectrum import VirtualSpectrum

SAMPLE_RATE = 240_000
# 4800: o enlace de dados do FS-2 (468,4 MHz). 1200: o beacon (145,9 MHz).
# Valores do firmware do TTC 2.0 (radio_0_config.h, radio_1_config.h).
BAUD = 4800
CENTER = 145_900_000.0
BLOCK_SAMPLES = 8192
GAP_S = 0.5
# O Si4463 do TTC 2.0 (PREAMBLE_TX_LENGTH = 4).
FS2_PREAMBLE_BYTES = 4
SYNCWORD = bytes((0x5D, 0xE6, 0x2A, 0x7E))
RAW_PAYLOAD = bytes(range(64))
# O que vai ao ar: embaralhado, como o NGHam do FS-2 (ver o topo).
PAYLOAD = em.ccsds_scramble(RAW_PAYLOAD)


def bits_of(data: bytes) -> np.ndarray:
    return np.unpackbits(np.frombuffer(data, dtype=np.uint8))


def find_packets(bits: np.ndarray, max_errors: int = 1,
                 payload_len: int = len(PAYLOAD)) -> list[tuple[int, bytes]]:
    """Syncword com até `max_errors` bits errados, como o detector; devolve
    (posição logo depois do syncword, `payload_len` bytes)."""
    sync = bits_of(SYNCWORD)
    payload_bits = payload_len * 8
    if len(bits) < len(sync) + payload_bits:
        return []

    windows = np.lib.stride_tricks.sliding_window_view(bits, len(sync))
    distance = np.count_nonzero(windows != sync, axis=1)
    found = []
    index = 0
    candidates = np.flatnonzero(distance <= max_errors)

    for position in candidates:
        if position < index:
            continue
        start = position + len(sync)
        if start + payload_bits > len(bits):
            break
        found.append((start, np.packbits(bits[start : start + payload_bits]).tobytes()))
        index = start + payload_bits

    return found


def run(snr_db: float | None, seconds: float, seed: int, doppler_hz: float,
        env: dict[str, str] | None = None, offset: int = 0, baud: int = BAUD,
        residual_hz: float = 0.0, preamble: int = FS2_PREAMBLE_BYTES,
        burst_phase: str = "random", gap_s: float = GAP_S, payload: bytes = PAYLOAD,
        step_at_s: float | None = None, step_hz: float = 0.0,
        pause_after: int | None = None, pause_s: float = 0.0) -> dict:
    doppler = em.PassDoppler(doppler_hz, seconds) if doppler_hz else None
    fs2 = em.fs2_beacon(CENTER, SAMPLE_RATE, baud, payload, gap_s=gap_s, doppler=doppler,
                        preamble_bytes=preamble)
    sps = SAMPLE_RATE // baud
    gap = int(round(gap_s * SAMPLE_RATE))
    pause = int(round(pause_s * SAMPLE_RATE))
    base = fs2.waveform
    burst = len(base) - gap

    # Comprimento de cada ciclo (rajada + silêncio), na ordem em que saem: com
    # a fase aleatória eles variam, e é daqui que sai onde cada rajada começa.
    # O primeiro ciclo começa com um silêncio, como ao vivo: sem ele, a
    # primeira rajada chegava com o rastreador de desvio sem histórico nenhum
    # e saía com o payload errado (com 4 bytes de preâmbulo não dá tempo de
    # ele assentar), por um motivo que só existe aqui.
    cycles: list[int] = []
    phase_rng = np.random.default_rng(seed + 1)

    def next_cycle() -> np.ndarray:
        lead = np.zeros(0 if cycles else gap, dtype=np.complex64)
        extra = int(phase_rng.integers(0, sps)) if burst_phase == "random" else 0
        # Uma pausa longa depois da rajada `pause_after` (0 = a primeira): o
        # fim de uma passagem, ou o satélite calado.
        if pause_after is not None and len(cycles) == pause_after:
            extra += max(pause - gap, 0)
        wave = np.concatenate((lead, base, np.zeros(extra, dtype=np.complex64)))
        cycles.append(len(wave))
        return wave

    fs2.regenerate = next_cycle

    # Desvio residual: o receptor sintonizado `residual_hz` abaixo do sinal,
    # que é o que sobra de uma correção de Doppler imperfeita (oscilador do
    # satélite, TLE, o dente de serra entre dois ajustes).
    spectrum = VirtualSpectrum(CENTER - residual_hz, SAMPLE_RATE, [fs2], snr_db=snr_db, seed=seed)
    # Degrau de desvio aos `step_at_s`: a sintonia muda e o erro passa a
    # `residual_hz + step_hz` (uma ressintonia, outra passagem).
    step_sample = None if step_at_s is None else int(step_at_s * SAMPLE_RATE)
    demod = GRSDemodulator(env={"GRS_DEMOD_BAUD": str(baud), **(env or {})})

    total = int(seconds * SAMPLE_RATE)
    # Atraso de `offset` amostras na primeira rajada: os símbolos do simulador
    # começam alinhados na amostra 0, e um sinal real não.
    buffer = bytearray(np.zeros(offset, dtype=np.complex64).tobytes())
    bits: list[int] = []
    fed = 0     # amostras entregues ao demodulador, contando o `offset`
    # (amostras, bits) no fim de cada janela: converte a posição de um pacote
    # no fluxo de bits em amostra. Bits x sps não serve: no silêncio o
    # sincronismo anda ao acaso, e o erro acumulado ao longo de minutos passa
    # de uma rajada.
    marks_samples, marks_bits = [0], [0]

    generated = 0
    while generated < total:
        if step_sample is not None and generated >= step_sample:
            spectrum.tune(CENTER - residual_hz - step_hz)
            step_sample = None
        buffer.extend(spectrum.block(BLOCK_SAMPLES).tobytes())
        generated += BLOCK_SAMPLES
        # Mesma regra do laço ao vivo: acumula até a janela e processa tudo.
        if len(buffer) >= demod.window_bytes:
            bits.extend(demod._process_samples(bytes(buffer)))
            fed += len(buffer) // 8
            buffer.clear()
            marks_samples.append(fed)
            marks_bits.append(len(bits))

    # Uma rajada conta como enviada se o QUADRO dela (não o silêncio depois)
    # terminou dentro do que o demodulador processou, com folga para o atraso
    # dos filtros.
    starts = offset + np.concatenate(([0], np.cumsum(cycles[:-1]))).astype(np.int64)
    starts[0] += gap    # o silêncio antes da primeira rajada
    latency = 4 * sps
    sent = int(np.count_nonzero(starts + burst + latency <= fed))
    packets = find_packets(np.array(bits, dtype=np.uint8), payload_len=len(payload))
    expected = payload
    ok = sum(1 for _, got in packets if got == expected)

    def burst_of(bit: int) -> int:
        sample = np.interp(bit, marks_bits, marks_samples)
        return int(np.searchsorted(starts, sample, side="right")) - 1

    received = {burst_of(start) for start, got in packets if got == expected}
    starts_bits = [start for start, _ in packets]
    return {
        # Número da rajada (0 = a primeira) de cada pacote que divergiu, e das
        # que não apareceram.
        "bad_bursts": [burst_of(start) for start, got in packets if got != expected],
        "lost_bursts": [k for k in range(sent) if k not in received],
        "sent": sent,
        "found": len(packets),
        "ok": ok,
        "diverge": len(packets) - ok,
        "bits_per_period": float(np.mean(cycles)) / sps if cycles else 0.0,
        "spacing": sorted(set(np.diff(starts_bits).tolist())) if len(starts_bits) > 1 else [],
        # A primeira rajada que começou depois do degrau de desvio.
        "step_burst": (int(np.searchsorted(starts, int(step_at_s * SAMPLE_RATE)))
                       if step_at_s is not None else None),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--snr", default="20", help="dB, ou 'none' para sinal limpo")
    parser.add_argument("--seconds", type=float, default=40.0)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--doppler", type=float, default=0.0, help="pico em Hz")
    parser.add_argument("--dc-tau", type=float, default=None,
                        help="GRS_DEMOD_DC_TAU_S, em segundos. Omitido = padrão do demodulador.")
    parser.add_argument("--timing", choices=["gardner", "mm"], default=None,
                        help="GRS_DEMOD_TIMING. Omitido = padrão do demodulador.")
    parser.add_argument("--offset", type=int, default=None,
                        help="Atraso em amostras da primeira rajada (fase de símbolo). Omitido = "
                             "meio símbolo (25 a 4800 baud, 100 a 1200).")
    parser.add_argument("--preamble", type=int, default=FS2_PREAMBLE_BYTES,
                        help="Bytes de preâmbulo 0xAA. Padrão 4, o do FS-2; o simulador usa 32.")
    parser.add_argument("--burst-phase", choices=["random", "fixed"], default="random",
                        help="random: cada rajada chega numa fase de símbolo qualquer, como no "
                             "ar. fixed: o ciclo é um número inteiro de símbolos e toda rajada "
                             "chega na fase da anterior (o que a bancada fazia antes).")
    parser.add_argument("--baud", type=int, default=BAUD,
                        help="4800 (dados, 468,4 MHz) ou 1200 (beacon, 145,9 MHz)")
    parser.add_argument("--residual", type=float, default=0.0,
                        help="Erro de sintonia fixo, em Hz (sinal fora do centro)")
    parser.add_argument("--gap", type=float, default=GAP_S,
                        help="Silêncio entre rajadas, em segundos")
    parser.add_argument("--payload", choices=["ccsds", "raw"], default="ccsds",
                        help="ccsds: 00..3F embaralhado, como o NGHam (equilibrado). raw: 00..3F "
                             "cru, com 37,5%% de uns (o que esta ferramenta usava antes).")
    parser.add_argument("--dc-tracker", choices=["hold", "gate"], default=None,
                        help="GRS_DEMOD_DC_TRACKER. Omitido = padrão do demodulador.")
    parser.add_argument("--dc-hold", type=float, default=None,
                        help="GRS_DEMOD_DC_HOLD_S, prazo da memória do hold, em segundos.")
    parser.add_argument("--step-at", type=float, default=None,
                        help="Degrau de desvio neste instante, em segundos de sinal")
    parser.add_argument("--step-hz", type=float, default=0.0,
                        help="Tamanho do degrau: o erro passa a residual + isto")
    parser.add_argument("--pause-after", type=int, default=None,
                        help="Depois desta rajada (0 = a primeira), uma pausa longa")
    parser.add_argument("--pause", type=float, default=0.0,
                        help="Duração da pausa longa, em segundos")
    args = parser.parse_args()
    if args.offset is None:
        args.offset = SAMPLE_RATE // args.baud // 2

    snr = None if args.snr.lower() == "none" else float(args.snr)
    env = {}
    if args.dc_tau is not None:
        env["GRS_DEMOD_DC_TAU_S"] = str(args.dc_tau)
    if args.timing is not None:
        env["GRS_DEMOD_TIMING"] = args.timing
    if args.dc_tracker is not None:
        env["GRS_DEMOD_DC_TRACKER"] = args.dc_tracker
    if args.dc_hold is not None:
        env["GRS_DEMOD_DC_HOLD_S"] = str(args.dc_hold)
    r = run(snr, args.seconds, args.seed, args.doppler, env, args.offset,
            args.baud, args.residual, args.preamble, args.burst_phase, args.gap,
            PAYLOAD if args.payload == "ccsds" else RAW_PAYLOAD,
            args.step_at, args.step_hz, args.pause_after, args.pause)

    lost = r["sent"] - r["ok"]
    # Um demodulador anterior ao Gardner não tem a opção: lá é sempre o M&M.
    timing = args.timing or getattr(GRSDemodulator, "DEMOD_DEFAULT_TIMING", "mm")
    # Idem: antes da task do rastreador, só havia o `gate`.
    tracker = args.dc_tracker or getattr(GRSDemodulator, "DEMOD_DEFAULT_DC_TRACKER", "gate")
    print(f"{args.baud} baud | {timing:7} | dc {tracker:4} | pre {args.preamble:2} B | "
          f"gap {args.gap:g} s | fase {args.burst_phase:6} | "
          f"residual {args.residual:+5.0f} Hz | SNR {args.snr:>4} dB | enviados {r['sent']:3} | "
          f"corretos {r['ok']:3} | divergentes {r['diverge']:3} | perdidos {lost:3} "
          f"({100 * r['ok'] / max(r['sent'], 1):5.1f}% íntegros)")
    print(f"           período médio {r['bits_per_period']:.2f} bits; espaçamentos vistos "
          f"{r['spacing'][:8]}; rajadas perdidas {r['lost_bursts'][:10]}; "
          f"divergentes {r['bad_bursts'][:10]}")
    if r["step_burst"] is not None:
        print(f"           degrau de {args.step_hz:+.0f} Hz aos {args.step_at:g} s: a primeira rajada "
              f"depois dele é a {r['step_burst']}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
