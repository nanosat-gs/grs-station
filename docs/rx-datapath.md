# Caminho de dados RX — o que foi adotado, e por quê

Documento de decisão dos Épicos A e B da *Fatia Vertical — Caminho de Dados
RX*. Registra o que se descobriu **lendo, compilando e rodando** os
repositórios adotados, a razão de cada ref pinado no `repos.txt`, e os
envelopes ZMQ que a fatia fechou.

Os blocos adotados vivem em **forks sob `nanosat-gs`**, todos na branch
`station`, criada a partir do ref que de fato roda em cada um. A relação de
fork foi preservada, então PR de volta para o `spacelab-ufsc` continua
funcionando.

Leia antes de "atualizar para a `main`": em dois dos três blocos, isso é uma
**regressão**.

## O cano

```
USRP N210 ─▶ grs-iq-rx/usrp ─┐
  (UHD)      250k→240k       │
RTL-SDR ──▶ grs-iq-rx (C) ───┼─ PUB :5556 (cf32_le, 240 kS/s) ─┬─▶ grs-demodulator ── PUB :5555 (bits) ─▶ grs-syncword-detector ─▶ PUB :5558 raw packets
simulador ▶ grs-sdr-sim ─────┤  todos respondem por grs-iq-rx  │
captura ──▶ grs-iq-replay ───┘                                 └──(tap)─▶ grs-iq-recorder ─▶ captura SigMF + índice

Station Manager ─ PUB :5581 [freq.vhf][doppler.vhf] ─▶ grs-frequency-synthesizer ─ PUB :5557 [tune] ─▶ fonte de IQ VHF
                 └────── [freq.uhf][doppler.uhf] ─▶ grs-frequency-synthesizer-uhf ─ :5557 ─▶ fonte de IQ UHF

A cadeia de cima é a do VHF (beacon, 145,9 MHz, 1200 baud). A UHF (dados,
468,4 MHz, 4800 baud) é a mesma cadeia com sufixo -uhf: grs-iq-rx-uhf,
grs-demodulator-uhf, grs-syncword-detector-uhf, grs-packet-archiver-uhf.

:5558 ─▶ grs-packet-archiver ─▶ Postgres mission_control.raw_packets (todo raw packet, append-only)
```

Uma fonte de IQ por vez, cada uma no seu profile — ver "Profiles" no fim.

| Porta | Quem BINDA | O quê |
|---|---|---|
| 5556 | `grs-iq-rx` | IQ, `cf32_le`, **sem frame de tópico** |
| 5555 | `grs-demodulator` | bits, **um byte por bit** (0x00/0x01), sem tópico |
| 5557 | `grs-frequency-synthesizer` | `[b"tune", <freq Hz ASCII>]` — nominal + Doppler, a cada segundo de passagem |
| 5581 | `station-manager` | `[b"freq", <Hz>]` no início da passagem (repetido a cada 30) e `[b"doppler", <Hz>]` a cada tick |
| 5558 | `grs-syncword-detector` | raw packets: `[tópico][JSON][payload]` |

## Refs pinados, e o motivo de cada um

### `grs-iq-rx` → `station`, a partir de `dev`

A impl. **C/RTL-SDR**, que é a que de fato recebe. A `dev_py` (Python,
Pluto/USRP) é um RX pela metade: herdou wrappers só-TX do
`spacelab-transmitter` e não tem `rx()`.

Confirmado no `main.c`:

- `zmq_bind(zmq_publisher, "tcp://*:5556")` — ele **binda**, todo mundo mais
  conecta;
- publica uma struct de dois `float` (I e Q), **sem cabeçalho e sem tópico** —
  é `complex64` little-endian, o `cf32_le` do SigMF;
- **um `zmq_send` por amostra**, 8 bytes por mensagem. É o que o B1 conserta
  primeiro: nessa forma não segura taxa real, e obrigaria o gravador a um
  `recv()` por amostra.

Compila limpo (dois warnings de variável não usada).

### `grs-demodulator` → `station`, a partir de `fix/demod` (**não** `dev`)

A `dev` **não roda**, e isto foi observado no container, não deduzido:

```
  File "/app/grs_demodulator/grsdemodulator.py", line 28, in <module>
    from gmsk import GMSK
ModuleNotFoundError: No module named 'gmsk'
```

O `__main__.py` põe o diretório **pai** no `sys.path`, mas o import é do
diretório do pacote. E mesmo resolvendo isso, o laço faz
`a, b = gmsk.demodulate(...)` numa função que devolve **três** valores.

Em `fix/demod` os imports são absolutos, `demodulate()` devolve dois valores, e
o buffer é lido com `np.frombuffer(buf, dtype=np.complex64)` — que é a
confirmação, dentro do código, de que o contrato de IQ é `cf32_le`.

**O que estava quebrado em `fix/demod`, e o B2 consertou:**

1. **Não publica.** O PUB :5555 está *bound*, e os bits saem por `print`. Há um
   `# TODO:` no lugar exato.
2. **`connect("tcp://localhost:5556")` hardcoded.** Dentro do container,
   localhost é o próprio container: ele sobe saudável, assina, e fica num
   `recv()` que nunca recebe nada. **Parece vivo e não processa uma amostra
   sequer.** Nenhuma variável de ambiente corrige — exige mudar o código.
3. **A janela de processamento está errada por ~10 000x.** A conta é
   `300 * (self._fs / self._bt) * 8 * 8`, mas `self._bt` é o produto BT (0.5),
   não amostras por símbolo. Dá cerca de **1,8 GB** acumulados antes de
   processar qualquer coisa. Com `fs/baud` no lugar de `fs/bt` seriam 192 kB.
4. **`DEMOD_DEFAULT_SAMPLE_RATE = 48 kHz` é inalcançável no RTL-SDR** — ver
   abaixo.

O miolo é um **discriminador de frequência**, agnóstico entre GMSK e 2GFSK.
Configurar para o FS-2 é baud e BT, não reescrever DSP.

### `grs-syncword-detector` → `station`, a partir de `01e3d04` (**não** `main`)

**A `main` não compila, e seria a implementação errada.** O último commit
(`0c3287d`, "removed bit expansion in favor of bit wise operations in bytes")
reescreveu o `syncword.c` para busca alinhada a **byte** sem que o
`syncword.h` acompanhasse: o header declara `SyncWord` com `bool* bits` e
`syncword_detect(bool*, ...)`; o `.c` declara `uint8_t* bytes` e uma assinatura
diferente.

Mesmo que compilasse, seria errado para este cano: o que sai do demodulador é
um fluxo de bits **sem sincronismo de byte**. Uma busca que só olha fronteiras
de byte acha o syncword em 1 de cada 8 passagens.

Em `01e3d04` a busca é bit a bit, com distância de Hamming e `lsb_first`
configurável — que é o que o Apêndice A da fatia descrevia (o documento estava
lendo o **header**, que a `main` deixou para trás).

**Mas `01e3d04` também não compila como está**, e por um motivo que se lê como
impossível:

```
syncword.c:47:5: error: conflicting types for 'syncword_detect';
                 have 'int(_Bool *, SyncWord *, int,  int)'
syncword.h:36:5: note: previous declaration of 'syncword_detect'
                 with type 'int(_Bool *, SyncWord *, int,  int)'
```

Os dois tipos são **idênticos no texto**. A causa é que o `.c` redeclara
`typedef struct {...} SyncWord;` depois de incluir o `.h`: em C, duas structs
anônimas declaradas separadamente são **tipos distintos**, e toda assinatura
passa a conflitar.

O conserto são três linhas — `<string.h>` faltando, o `typedef` duplicado, e
um `int main()` de sobra que daria símbolo duplicado ao linkar com o serviço —
e hoje é um **commit na `station`** (`37001e6`). Antes dos forks isso vivia
como um *carry patch* aplicado no `docker build`; ter push no fork foi o que
permitiu virar história de verdade.

O teste de fumaça (`test/syncword_smoke.c`, no próprio repositório) roda como
**portão de build** via `make check`:

```
ok: exact match at a misaligned offset -> 132
ok: one bit error, tolerated -> 132
ok: one bit error, not tolerated -> -1
ok: empty stream, nothing found -> -1
```

### `grs-frequency-synthesizer` → `station`, a partir de `master`

`master` e `dev` têm o mesmo conteúdo no upstream: um arquivo, a classe
`FrequencySynthesizer`, sem ponto de entrada. A conta e o protocolo estavam
certos (`tune` = `freq` + `doppler`). A `station` muda três coisas:

- **`main` com os endereços por argumento**, para rodar como processo
  próprio. O README do upstream diz que o Station Manager instancia a classe;
  o diagrama da estação põe o sintetizador no Station Server, ao lado do
  receptor, e o Station Manager no Control Server. Seguimos o diagrama.
- **`freq` repetido não zera o Doppler.** O Station Manager reenvia a nominal
  a cada 30 anúncios, para quem conectou no meio da passagem. No upstream,
  cada reenvio zerava o Doppler e mandava o receptor de volta à nominal por
  ~1 s — com 3 kHz de desvio, um buraco a cada 30 s.
- **Mensagem malformada é descartada**, em vez de encerrar o laço com
  exceção (só `zmq.Again` era tratado).

As duas correções servem a qualquer usuário do upstream: candidatas a PR.

## Correção de Doppler, ponta a ponta

```
TC Scheduler ─ track_satellite(downlink_frequency_hz) ─▶ Station Manager
Station Manager ─ :5581 [freq][doppler] ─▶ grs-frequency-synthesizer ─ :5557 [tune] ─▶ receptor
```

Malha ABERTA: o Doppler é previsto pelo TLE, ninguém mede o sinal. A
frequência de downlink é cadastrada por satélite no painel do operador.

Medido no compose, com o simulador imitando a ISS (Doppler da órbita real,
geometria própria do simulador) e uma passagem sintética do `station_demo.py`:

| Fase | Sinal em relação ao centro | Pacotes íntegros |
|---|---|---|
| sem passagem (sintetizador calado) | −1250 Hz | 0 de 39 |
| passagem rastreada | 0 a 2 Hz | todos, 0 divergentes |
| sintetizador parado no meio | deriva de 16 a 82 Hz em 48 s (receptor fica na última sintonia) | todos |
| sintetizador religado | volta a −4 Hz em ~26 s | todos |

O rotor não sentiu nenhuma das fases: o apontamento não passa pelo
sintetizador.

Coisas a saber:

- **Religado no meio da passagem, ele leva até ~30 s para retomar.** Descarta
  os `doppler` até o Station Manager reenviar o `freq` (a cada 30 anúncios).
  Nesse meio-tempo o receptor fica na última sintonia, que é o certo.
- **O `[doppler]` sai a cada tick, com o satélite acima ou abaixo do
  horizonte.** A elevação mínima de apontamento só decide se o rotor se move.
  (Uma versão anterior deste documento dizia o contrário; o código nunca fez
  isso.)
- **A frequência cadastrada tem de ser a que o satélite transmite** (no
  simulador, a do FS-2). Diferença ali é um offset que nenhuma correção de
  Doppler tira; o painel do simulador avisa.
- **Fim da passagem: o receptor fica na última sintonia** (até ~3 kHz da
  nominal) até a próxima passagem mandar `freq`. Entre passagens não há o que
  receber.
- **Dongle RTL-SDR:** o `grs-iq-rx` em C segue o `tune` com
  `--tune-source` (uma thread chama `rtlsdr_set_center_freq` com a leitura
  em andamento, como o `rtl_tcp` faz), e o `bridge-rtltcp` do profile
  `rtltcp` traduz cada `tune` num `SET_FREQUENCY`. Nos dois o compose aponta
  para o sintetizador; `RTLSDR_TUNE_SOURCE=` (vazio) volta à sintonia fixa.
  Não validado com dongle: o transiente do PLL a cada re-sintonia é o mesmo
  risco em aberto do USRP.
- **USRP:** o `tune_source` vem do `sdr.json` salvo pelo painel; sem arquivo
  salvo, de `GRS_IQ_RX_DEFAULT_TUNE_SOURCE` (o compose aponta para o
  sintetizador). Um "Salvar" com o campo vazio desliga o `tune` de propósito.

## Os envelopes, fechados (Épico B)

### IQ, na :5556

Uma mensagem por bloco, **sem frame de tópico**, payload em `complex64`
little-endian intercalado (`cf32_le`).

Sem tópico de propósito: o demodulador faz um `recv()` simples, e um frame de
tópico na frente viraria a primeira mensagem dele. A impl. Python do `iq-rx`
prefixa `iq_data`, e é exatamente por isso que ela não casa.

Antes o `grs-iq-rx` fazia um `zmq_send` **por amostra** — 8 bytes por
mensagem, um quarto de milhão de mensagens por segundo a 240 kS/s.

### Bits, na :5555

Uma mensagem por janela, sem tópico, **um byte por bit** (0x00 ou 0x01).

Um byte por bit, e não bits empacotados, porque o próximo estágio busca sobre
um `bool*` — que é exatamente este layout. O consumidor faz o cast e roda, sem
desempacotar e sem ordem de bit para errar aqui. Custa 8× a banda: 4,8 kB/s a
4800 baud, contra 1,9 MB/s de IQ entrando.

### Raw packets, na :5558

Três frames: `[tópico "raw_packet"][cabeçalho JSON][payload empacotado]`.

```json
{"seq":0,"bit_offset":290,"bits":512,"bytes":64,
 "max_sync_errors":1,"syncword":"5DE62A7E",
 "bit_order":"msb_first","detected_at":"2026-09-22T12:00:00Z"}
```

O payload tem tamanho **fixo** porque este estágio não sabe onde o frame
termina: o comprimento vive dentro do NGHam, e parsear NGHam é trabalho do
decodificador. Publica-se uma fatia generosa e o decodificador pega o que
precisa: **258 bytes** (`GRS_SYNCWORD_PACKET_BYTES`), 3 de size tag + 255 do
maior codeword NGHam. Até a fatia de decodificação eram 255, "o maior frame",
esquecendo o size tag. Todo pacote com mais de 188 bytes de payload chegava
cortado e nunca decodificaria. O `grs-telemetry-decoder` achou isso no teste
de enlace (`tests/test_link.py` lá).

`max_sync_errors` é a **tolerância** em vigor, não a distância medida —
`syncword_detect` devolve só um índice. O nome é esse para ninguém o ler como
qualidade por pacote.

`bit_offset` é a posição absoluta do primeiro bit **depois** do syncword. É o
que permite localizar um pacote que decodifica mal dentro do IQ que o
produziu.

Empacotado aqui e um-byte-por-bit na entrada porque o enquadramento em bytes
**começa** no syncword: antes dele não há fronteira de byte — que é a razão
de a busca ser bit a bit — e depois dele há.

### Os raw packets vão para o banco

PUB não guarda nada: um pacote publicado sem assinante está perdido. O
`grs-packet-archiver` (mesma imagem do `grs-iq-recorder`, comando
`archive-packets`) assina a :5558 e grava cada raw packet em
`mission_control.raw_packets`, append-only: horário de recepção em solo (µs),
`detected_at`, `detector_seq`, `bit_offset`, o payload cru, o SHA-256 dele, o
cabeçalho JSON inteiro e a sessão do arquivador. É o cru que o
`grs-telemetry-decoder` lê, e relê quando muda de versão. Ver
"Decodificação" no fim.

Banco fora não perde pacote: o lote fica num buffer e é regravado quando o
banco volta. Medido com o Postgres parado 15 s e o simulador transmitindo:
voltou a gravar 3 s depois de o banco subir, sequência do detector sem
buracos.

## O cano provado sem rádio

`tools/inject_iq.py` ocupa o lugar do SDR e publica IQ sintético no envelope
loteado; `tools/collect_packets.py` assina a outra ponta. O DSP da modulação é
o do **próprio demodulador** (a classe `GMSK`), para não escrever um modulador
nosso só para testar o deles.

Resultado de 20 pacotes, com sinal **sem ruído nenhum**:

```
pacotes: 20   byte-exatos: 15   divergentes: 5
```

### O que isso revela, e é o próximo problema a atacar

Os cinco divergentes **não são aleatórios**:

- são sempre o **mesmo** payload errado (`...0405 0607` sai como `...0407 8707`);
- caem sempre no **4º pacote**, com regularidade de relógio;
- o espaçamento entre pacotes é de **803 bits**, quando o frame tem 800.

Três bits de sobra por frame. Cerca de dois vêm da cauda do filtro gaussiano
do modulador (o `inject_iq` gera 40101 amostras onde 800 símbolos × 50 dariam
40000), mas o resto é **deriva do sincronismo de tempo** — e num sinal
sintético, sem ruído, sem Doppler e sem desvio de relógio, o Mueller & Muller
deveria entregar exatamente 800.

Um quarto dos pacotes corrompidos no caso mais fácil possível era o número a
levar para a próxima etapa.

### Resolvido — dois defeitos no demodulador

Medido com `tools/bancada_demod.py` (sinal do `grs-sdr-sim` passando pelo
`GRSDemodulator` real, com as mesmas janelas do serviço ao vivo, conferindo
os 64 bytes de cada pacote):

1. **Cada etapa recomeçava do zero a cada janela.** O sincronismo M&M jogava
   fora onde o último passo de símbolo caía além do fim da janela, e a janela
   seguinte recomeçava até um símbolo inteiro fora de fase — a "deriva do
   sincronismo" acima era isto. O filtro casado (`convolve "same"`), o discriminador e a
   remoção de DC (média da janela) também não guardavam estado.
2. **O ganho do M&M estava em unidade errada.** Escrito por símbolo, aplicado
   a `mu` contado em amostras: 50x fraco demais a 50 amostras por símbolo. O
   laço não rastreava nada. Funcionava no simulador só porque os símbolos dele
   começam alinhados na amostra 0 — por isso a bancada agora atrasa o sinal
   de propósito (`--offset`), senão o defeito passaria de novo por sorte.

Pacotes íntegros em 40 s de sinal (~60 rajadas):

| Cenário | Antes | Depois |
|---|---|---|
| sem ruído | 44 de 59 | 60 de 60 |
| SNR 10 dB | 41 de 59 | 60 de 60 |
| SNR 5 dB (antes) / 3 dB (depois) | 37 de 59 | 60 de 60 |

O "antes" foi medido com os símbolos alinhados na amostra 0 — o caso de SORTE
do código antigo. O "depois" vale para as fases 0, 13, 25 e 37 amostras.

A remoção de DC virou uma média exponencial contínua que só aprende com
amostras de sinal (o ruído dos silêncios não a puxa para zero). Com o
sincronismo já corrigido, contra a média da janela: igual até 300 Hz de
desvio residual (60 de 60), melhor a 500 Hz (52 contra 37). O "só aprende
com sinal" não se confirmou: o portão deixava passar ~75% do ruído, e com o
preâmbulo de 4 bytes do FS-2 isso apareceu. Ver "Resolvido na bancada RF — o
rastreador de desvio esquecia entre rajadas".

A única falha que sobra sem ruído é a rajada que começa no instante exato em
que o demodulador liga, antes de o sincronismo convergir. Acima de ~1 kHz de
desvio nenhuma remoção de DC resolve: o Doppler tem de ser corrigido pela
sintonia (Station Manager → sintetizador → `tune`) — ver "Correção de
Doppler, ponta a ponta".

### Resolvido na bancada RF — o M&M era cego no preâmbulo

Branch `test/bancada-rf` do `grs-demodulator` (versão de bancada, não
integrada à `station`).

Com o Si4463 do Pi como verdade (ele recebe tudo o que a Bluepill transmite),
a estação perdia quadros nas duas cadeias. Não era transporte nem o Pi: era o
sincronismo de tempo. A/B ao vivo em 26/11/2026, beacon a cada 5 s, mesmo
preâmbulo de 32 bytes:

| Demodulador | VHF | UHF |
|---|---|---|
| M&M (10 min) | 6 de 120 perdidos (5,0%) | 11 de 120 (9,2%) |
| Gardner (20 min) | 0 de 240 | 0 de 240 |

Depois, com o simulador do Pi remodulando com os 4 bytes do Si4463:

| Demodulador | VHF | UHF |
|---|---|---|
| M&M (10 min) | 11 de 117 perdidos (9,4%) | 6 de 117 (5,1%) |
| Gardner (10 min) | 0 de 120 | 0 de 120 |

Contado pelos buracos no `bit_offset` do detector (um quadro por beacon, a
`período × baud` bits do anterior), e não por horário: a 1200 baud o
`received_at` chega 1,5 a 5,5 s depois do quadro (a janela de 2 s do
demodulador mais a fatia de 258 bytes do detector), e casar por horário com
folga curta inventa perdas no VHF.

- O erro do Mueller & Müller compara alturas de símbolos vizinhos ponderadas
  pelas decisões. Num preâmbulo `1010...` todos os picos têm a mesma altura,
  em qualquer fase: **o erro é exatamente zero**. O laço só começava a
  corrigir no syncword.
- No silêncio entre rajadas o M&M segura a fase. Uma rajada que chega a uma
  fração de símbolo da anterior (o intervalo entre quadros quase nunca é um
  número inteiro de símbolos) perde bits isolados do sync, e o detector
  (até 1 erro) descarta o quadro. O payload saía bom.
- A `bancada_demod.py` não via porque o ciclo dela era um número inteiro de
  símbolos (toda rajada na fase da anterior; o `--offset` só deslocava a
  primeira) e o preâmbulo era de 32 bytes. **O FS-2 manda 4**, e com 4 o
  M&M perde muito mais.

A troca é o **Gardner** (`timing_sync/gardner.py`): usa a amostra entre dois
símbolos, trava durante o preâmbulo, com o erro normalizado pelo próprio par
de amostras e interpolação linear (sem ela, meio símbolo é um ponto fixo da
grade de amostras, e a rajada que chegava ali atravessava o preâmbulo parada).
`GRS_DEMOD_TIMING=mm` volta ao M&M sem rebuild, para comparar.

Pacotes íntegros, `tools/bancada_demod.py`, SNR 20 dB:

| Condição | M&M | Gardner |
|---|---|---|
| 4800 baud, preâmbulo 32 B, rajadas na mesma fase (a bancada antiga) | 89 de 89 | 89 de 89 |
| 1200 baud, idem | 101 de 101 | 101 de 101 |
| 4800 baud, preâmbulo 4 B, fase aleatória (o FS-2) | 84 de 96 | 96 de 96 |
| 1200 baud, idem | 68 de 121 | 121 de 121 |

- Com SNR baixo, o Gardner perde o mesmo que o M&M no melhor caso dele
  (rajadas todas na mesma fase), até o SNR em que os dois falham.
- Na gravação real do FloripaSat-1 (`tests/test_rx_real_signal.py`), o
  Gardner acha todos os quadros que o M&M achava e mais um NGHam: 3 contra 2.
- O modo bancada do `grs-sdr-sim` passou a remodular com os 4 bytes do Si4463
  (era 32), para a bancada ver o preâmbulo do satélite.

### Resolvido na bancada RF — o rastreador de desvio esquecia entre rajadas

Branch `test/bancada-rf` do `grs-demodulator`, como o Gardner. Task:
`azure-devops/task-bancada-e1-rastreador-desvio.md`.

O erro de sintonia que sobra depois da correção de Doppler vira um nível DC
na saída do discriminador, e o DC faz errar os bits isolados do syncword. O
rastreador de antes (`gate`) estimava esse DC por uma média ponderada pelo
portão do discriminador (|f| < 3 desvios nominais). O ruído sai estreito do
passa-baixa e ~75% dele passa no portão: num silêncio de 0,5 s o rastreador
perdia quase todo o desvio e começava cada rajada com ~10% dele. Com 32
bytes de preâmbulo dava tempo de reaprender antes do sync; com os 4 do FS-2,
não. A 1200 baud a estação ficava íntegra só até ~50 Hz de erro.

O rastreador novo (`hold`, `grs_demodulator/dc_tracker.py`):

- **Presença de sinal pela envoltória**, e não por nível. O 2GFSK tem
  envoltória constante; o ruído, de Rayleigh. var(|y|²)/média(|y|²)², numa
  média de 2 símbolos, dá ≤ 0,035 no sinal limpo (mesmo a 600 Hz de desvio)
  e ~0,8 no ruído; o limiar é 0,25, e o sinal é visto a partir de ~9 dB de
  SNR na banda do passa-baixa. Um piso de ruído com limiar de potência não
  serviria: o `grs-sdr-sim` (inclusive no Pi) dimensiona o ruído pela
  potência do sinal em cada bloco de 8192 amostras, e o bloco em que a
  rajada começa tem menos ruído que o silêncio.
- **Corrida mínima de 6 símbolos.** O ruído ainda cai abaixo do limiar em
  ~0,1% das amostras, mas por no máximo ~3 símbolos seguidos (medido em
  60 s). Sem a corrida mínima, esses alarmes falsos renovavam o prazo da
  memória e puxavam a estimativa (9% em 30 s de ruído).
- **Média que só anda com sinal.** Numerador e denominador ficam parados no
  silêncio, e a constante de tempo (0,2 s, no máximo 720 símbolos: 0,15 s a
  4800 baud) é contada em tempo de sinal. Partindo do zero, a média é a das
  amostras desde a partida: na primeira rajada, a do preâmbulo.
- **Memória com prazo** (`GRS_DEMOD_DC_HOLD_S`, 60 s): depois disso sem
  sinal, a estimativa é descartada e a próxima rajada parte do zero. Uma
  passagem nova, ou outro satélite na cadeia, não herda o desvio.
- Dividir o fluxo em janelas não muda um bit da saída (há teste).
- `GRS_DEMOD_DC_TRACKER=gate` volta ao de antes, sem rebuild
  (`RX_DEMOD_DC_TRACKER` no `.env`, para as duas cadeias).

Medido na `tools/bancada_demod.py` (preâmbulo de 4 bytes, fase aleatória,
payload embaralhado), padrão `hold` contra o `gate`:

| Cenário | `gate` | `hold` |
|---|---|---|
| Tolerância, 1200 baud, SNR 20 e 10 dB | 95% a 100 Hz, nada a 200 | íntegro até 600 Hz, nada a 800 |
| Tolerância, 4800 baud, SNR 20 e 10 dB | íntegro até 300 Hz, 86% a 400, nada a 500 | íntegro até 1000 Hz (o maior medido) |
| 30 s entre rajadas (1200 a 300 Hz, 4800 a 400 Hz) | — | 19 de 19, nos dois SNRs |
| Degrau de desvio (1200: +300 → −300 Hz; 4800: +400 → −400 Hz) | — | só a primeira rajada depois dele se perde |
| Memória errada: +200 Hz, 70 s calado, −200 Hz (1200 baud) | 0 de 29 | 29 de 29 |
| SNR −9 dB, 1200 baud, 0 / 100 Hz (203 rajadas) | 144 / 65 | 161 / 154 |
| SNR −3 dB, 4800 baud, 0 / 100 Hz (193 rajadas) | 156 / 137 | 156 / 159 |

Ao vivo na bancada RF (27/11/2026), com a portadora do simulador do Pi
deslocada (+200 Hz VHF, +300 Hz UHF, `carrier_offset_hz` pelo painel) e
beacon a 5 s: com o `hold`, 0 de 120 perdidos nas duas cadeias em 10 min;
com o `gate`, a VHF perdeu os 59 quadros de 5 min, e a UHF, dentro dos
300 Hz que ele tolerava, nenhum. Contado pelo `bit_offset`
(`bancada-rf/testes/2026-11-27_rastreador_desvio/`).

A 800 Hz, a 1200 baud (2,7 desvios nominais), o portão do discriminador
corta metade das amostras do sinal e o `hold` também perde tudo; ali, como
antes, quem corrige é a sintonia.

Limites conhecidos:

- **Payload não embaralhado desloca a estimativa.** A média do discriminador
  é o desvio MAIS o desequilíbrio dos bits. O NGHam do FS-2 embaralha
  (CCSDS) e os bits chegam equilibrados; o `00 01 ... 3F` cru, com 37,5% de
  uns, desloca −0,21 do desvio nominal, e a primeira rajada depois de uma
  partida do zero se perde (38 de 39 a 1200 baud e 63 de 64 a 4800, contra todas com o `gate`). Por isso a `bancada_demod.py`
  passou a embaralhar o payload (`--payload raw` reproduz o de antes), e o
  teste do Gardner com o preâmbulo do FS-2 passou a usar bytes aleatórios.
  Um satélite sem embaralhamento pediria a média só do preâmbulo (a
  abordagem 2 da task), que não depende dos dados.
- **Com SNR muito baixo e desvio exatamente zero**, o `gate` acerta por
  acaso: a estimativa dele fica perto de zero porque aprende com o ruído. A
  4800 baud e −6 dB (onde as duas cadeias já perdem ~88%), o `hold` fica com 21 de 193 rajadas e o `gate` com 25.
  Com qualquer desvio, o `hold` ganha.
- Uma portadora pura dentro da banda (espúrio de DC do RTL-SDR, por exemplo)
  tem envoltória constante e é tomada por sinal, como já era pelo portão.

## A armadilha de taxa de amostragem

O RTL-SDR aceita **225001–300000** e **900001–3200000** S/s. Fora disso o
driver **não dá erro** — entrega outra taxa, em silêncio.

O `grs-demodulator` tem `DEMOD_DEFAULT_SAMPLE_RATE = int(48e3)`, que está fora
dos dois intervalos. Ninguém pode simplesmente configurar o `grs-iq-rx` para
48 kS/s: ou o demodulador ganha uma etapa de decimação, ou passa a trabalhar na
taxa do SDR.

Por isso o perfil e o compose usam **240 kS/s**: é válido no RTL-SDR, e
`240000 / 4800 = 50` amostras por símbolo, exato. Repare que o `dev` do
demodulador usava `225001` — o mínimo do RTL-SDR — o que sugere que a versão
original sabia disso e o `fix/demod` regrediu.

É uma decisão de B1/B2 que **não estava no documento da fatia**: o §4 lista o
baud como a última incerteza de RF, mas a taxa de amostragem é uma segunda,
independente dela.

### E o USRP N210 tem a sua própria grade

O rádio da estação é um USRP N210, não um RTL-SDR. Ele só gera
**100 MHz / N**, e 240 kS/s não está nessa grade (÷ 416,67): o UHD também
arredonda **sem erro**. E o demodulador não tolera diferença nenhuma —
medido na `tools/bancada_demod.py`, com o sinal a 240 kS/s e o demodulador
achando que era outra taxa:

| Demodulador configurado para | Diferença | Pacotes íntegros |
|---|---|---|
| 240 000 | 0 | 60 de 60 |
| 239 808 (100 MHz ÷ 417) | 0,08% | ~22 de 60 |
| 240 385 (100 MHz ÷ 416) | 0,16% | 2 de 60 |

Então a taxa do **cano** continua 240 kS/s para todas as fontes, e o
receptor USRP (`grs-iq-rx/usrp`) pede **250 kS/s** ao N210 (exato, ÷ 400) e
reamostra por **24/25** (exato) antes de publicar. Ida e volta
240k → 250k → 240k pelo demodulador real: 60 de 60, de sinal limpo a SNR
3 dB. Se o aparelho entregar uma taxa sem razão exata com a do cano, o
receptor recusa conectar e diz por quê.

## Onde moram os arquivos, e por quê

Os Dockerfiles ficaram aqui por herança de quando os blocos eram consumidos
direto do `spacelab-ufsc`. Com fork já dá para movê-los para dentro de cada
repositório, e manter aqui continua valendo a pena por um motivo: mantém o
diff contra o upstream pequeno, e o PR de volta mais fácil de ler.

As ferramentas de teste do cano também moram aqui, porque são da estação e não
de nenhum bloco:

```
docker/grs-iq-rx.Dockerfile         receptor C/RTL-SDR
docker/grs-iq-rx-usrp.Dockerfile    receptor USRP (python3-uhd), pasta usrp/ do mesmo fork
docker/grs-demodulator.Dockerfile
docker/grs-syncword-detector.Dockerfile
tools/inject_iq.py          publica IQ sintético no lugar do SDR
tools/inject_bits.py        publica bits, para isolar o detector
tools/tap_bits.py           lê a saída de bits do demodulador
tools/collect_packets.py    assina os raw packets
tools/bancada_demod.py      mede pacotes íntegros do demodulador, offline e determinístico
                            (padrão: preâmbulo de 4 B e fase aleatória, como o FS-2)
```

O build context é `repos/<bloco>`; só o Dockerfile é externo. Com os forks, o
carry patch e o contexto nomeado do BuildKit deixaram de ser necessários: o
teste de fumaça mudou-se para dentro do repositório do syncword, onde
pertence.

O `grs-iq-recorder` é nosso, então o Dockerfile dele mora no próprio
repositório, como nos outros blocos da estação.

## Dois rádios: um downlink por faixa

O FS-2 desce em duas portadoras, e os valores vêm do firmware do rádio de
bordo (`spacelab-ufsc/ttc2`, `firmware/config/radio_*_config.h`, iguais em
todas as branches), que bate com a coordenação IARU do GOLDS-UFSC:

| Enlace | Frequência | Taxa | Desvio | Cadeia |
|---|---|---|---|---|
| beacon | 145,9 MHz | 1200 baud | 300 Hz | VHF (sem sufixo) |
| dados | 468,4 MHz | 4800 baud | 1200 Hz | UHF (`-uhf`) |
| carga útil (EDC) | 401,635 MHz | 400 bps BPSK | — | uplink, fora daqui |

A documentação da missão (`floripasat2-doc`) mistura versões antigas (437,
450, 462,5 MHz; 9600 baud) e não deve ser usada para frequência.

Como funciona:

- **Cadastro:** cada satélite tem uma lista de downlinks (nome, frequência,
  ligado), no detalhe do satélite no painel. A ordem importa: o primeiro
  ligado é a referência do Doppler, e numa faixa com dois fica o primeiro.
- **Rádios:** `STATION_RADIOS` no compose (`vhf=143000000-148000000,
  uhf=462000000-470000000`), lido pelo Station Manager (que roteia) e pelo TC
  Scheduler (que mostra no painel quem ouve cada downlink). Um downlink fora
  de todas as faixas não é ouvido, e o painel avisa no cadastro.
- **Doppler:** a spacelab-tracking calcula o da referência; os outros saem
  por proporção (o desvio é f·v/c). Calculado para o meio do intervalo entre
  dois ajustes, o que reduz o erro de dente de serra pela metade.
- **Canais:** cada rádio no seu tópico (`freq.vhf`, `doppler.uhf`), um
  sintetizador por rádio (`--channel`). Cuidado com o prefixo do ZMQ:
  assinar `freq` também recebe `freq.vhf` — quem assina compara o tópico
  inteiro.
- **Banco:** um arquivador por cadeia; `raw_packets.radio` diz de onde veio.

Tolerância a erro de sintonia, medida na bancada (`tools/bancada_demod.py
--baud --residual`), 40 s de rajadas. Com o sinal do FS-2 (preâmbulo de 4
bytes, fase aleatória, payload embaralhado), o Gardner e o rastreador de
desvio `hold`:

| Taxa | SNR 20 dB | SNR 10 dB |
|---|---|---|
| 1200 baud (beacon) | íntegro até 600 Hz, nada a 800 | íntegro até 600 Hz, nada a 800 |
| 4800 baud (dados) | íntegro até 1000 Hz (o maior medido) | íntegro até 1000 Hz |

Com o rastreador de antes (`gate`), que esquecia o desvio entre rajadas, eram
~50 Hz a 1200 baud e 300 Hz a 4800; com preâmbulo de 32 bytes, 300 e 400 Hz.
Ver "Resolvido na bancada RF — o rastreador de desvio esquecia entre
rajadas". O M&M, nas condições do FS-2, é pior ainda (46% a 50 Hz em 1200
baud, com o `gate`).

O pior dente de serra, numa passagem a pino, é de ~59 Hz/s em VHF e ~176
Hz/s em UHF; com o Doppler calculado para o meio do intervalo de 1 s, ±29 e
±88 Hz. Cabe. O que ainda não cabe é o oscilador do satélite: o rádio
declara cristal de ±10 ppm (até ±1,5 kHz em VHF, ±4,7 kHz em UHF). A
frequência cadastrada tem de ser a MEDIDA nas primeiras passagens.

Medido no compose, com os dois simuladores imitando a ISS e uma passagem
sintética: sem correção, 0 pacotes nas duas cadeias (−526 e −1682 Hz); com
correção, as duas a ≤1 Hz do centro, 67 de 66 no VHF e 119 de 116 no UHF
(íntegros passa de enviados pelos que ainda estavam a caminho na contagem),
e o Doppler da estação e o do simulador concordando em 0–1 Hz.

Dois defeitos que só a segunda cadeia mostrou:

- **O detector pulava o pacote seguinte.** Depois de publicar, ele avançava
  a fatia inteira de 255 bytes (2040 bits), e o syncword seguinte, se caísse
  ali dentro, sumia. A 1200 baud o simulador manda uma rajada a cada 1400
  bits: metade dos pacotes, nenhum corrompido, simplesmente nunca
  publicados. Agora ele avança só até o fim do syncword encontrado. O mesmo
  valeria para frames NGHam curtos em sequência no enlace de dados.
- **Pacote no rádio errado.** O ZMQ resolve o nome uma vez e reconecta no IP
  antigo. Recriando os dois detectores juntos, o Docker deu ao detector VHF
  o IP do UHF, e o arquivador UHF passou a gravar pacotes do beacon como
  "uhf". Por isso a sub-rede tem IP fixo para quem publica ZMQ (fim do
  `docker-compose.yml`). As fontes de IQ de uma cadeia dividem o mesmo IP:
  subir duas juntas falha com erro, em vez de disputarem a porta em silêncio.

## Ajuste fino da sintonia (AFC): o bloco FFT fecha a malha

O Doppler é **previsto** pelo TLE: a correção acima é de malha aberta. O que
ela não vê é o erro do oscilador do satélite (o TTC 2.0 declara cristal de
±10 ppm: até ±1,5 kHz em VHF, ±4,7 kHz em UHF) e o erro do TLE — muito além
dos ~200–300 Hz que o demodulador tolera.

```
grs-fft (um por rádio, ao lado do IQ) ──afc.<rádio>──▶ Station Manager ──offset.<rádio>──▶ sintetizador
                                      ──fft.<rádio>──▶   (repasse :5583) ──▶ Spectrum Monitor (futuro)
```

- **Mede o `grs-fft`:** espectro de Welch (4096 pontos, 4 médias, 68 ms por
  quadro), e por rajada o centro de massa do sinal dentro de uma janela de
  ±8 kHz. Só vale com SNR ≥ 6 dB e largura de GFSK naquela taxa — portadora
  pura e sinal largo demais são recusados.
- **Decide o Station Manager:** integra (`afc_step`: ganho 0,5, passo ≤ 2 kHz,
  total ≤ 8 kHz), só durante a passagem e no rádio roteado, descartando o que
  chega logo depois de um ajuste (feito com a sintonia velha). Anuncia
  `offset.<rádio>` a cada tick; cada passagem começa do zero.
- **Soma o sintetizador:** `tune` = nominal + Doppler + desvio.
- **Aprende o banco:** quando a malha converge (≥ 3 ajustes, resíduo ≤ 50 Hz),
  o Scheduler grava o desvio em `satellite_downlinks.measured_offset_hz`, e o
  painel o mostra com "Aplicar" — corrige a frequência no rascunho; o
  operador salva.

Medido no compose, com a ISS, uma passagem sintética e o simulador com erro
de oscilador de +1200 Hz (beacon VHF) e −3000 Hz (dados UHF):

| | VHF | UHF |
|---|---|---|
| só Doppler previsto | sinal a +1200 Hz, 0 de 26 pacotes | sinal a −3000 Hz, 0 de 45 |
| com o FFT | ajuste +1194 a +1203 Hz em ~6 s, sinal a 2–7 Hz, pacotes voltam | ajuste −2971 Hz, sinal a < 30 Hz, pacotes voltam |
| guardado no banco | +1203 Hz | −3056 Hz |

**A premissa: dados equilibrados.** O centro de massa cai na portadora porque
os dois tons pesam igual. O NGHam embaralha com a sequência CCSDS
(`ccsds_scrambler.c` no TTC 2.0) e garante isso. O payload do simulador
(`00 01 02 ... 3F`, 37,5% de uns) enviesava a medida em −50 Hz; o simulador
passou a embaralhar com a mesma sequência.

## Profiles

O caminho de recepção **não sobe** num `docker compose up` comum. Um profile
por fonte de IQ; todas bindam a :5556 e respondem pelo nome `grs-iq-rx`,
então nunca sobem juntas e o resto do cano não sabe qual está ali:

| Profile | Fonte de IQ | Quando |
|---|---|---|
| `rx` | `grs-iq-rx-usrp` e `grs-iq-rx-usrp-uhf` — dois N210, painéis em `localhost:8091` e `:8092` | os rádios da estação |
| `rtlsdr` | `grs-iq-rx` — o receptor em C do plano original, só VHF, segue `tune` | quem tiver um dongle num host Linux |
| `rtltcp` | `grs-iq-rx-rtltcp` — o mesmo dongle servido pelo `rtl_tcp` no host, só VHF, segue `tune` | dongle em Docker Desktop (Windows), que não passa USB |
| `rxsim` | `grs-sdr-sim` e `grs-sdr-sim-uhf` — painéis em `localhost:8090` e `:8093` | sem hardware |
| `bancada` | `grs-bancada-gw` e `grs-bancada-gw-uhf` — gateways para o Raspberry Pi da bancada RF (`BANCADA_PI_HOST`); painéis no Pi, `:8090` e `:8093` | bancada RF, etapa 1: Si4463 na estação, Bluepill no satélite |
| `replay` | `grs-iq-replay` — uma captura, sob demanda | regressão offline |

```powershell
docker compose --profile rx up -d --build
# replay, com a fonte ao vivo desligada:
docker compose stop grs-iq-rx-usrp
docker compose run --rm --use-aliases grs-iq-replay replay /app/captures/<nome> --count-packets
```

O receptor USRP fica **de pé sem o rádio** e mostra no painel por que não
conectou. O receptor em C, sem dongle, sai com `EXIT_FAILURE` — e em Docker
Desktop no Windows não há passagem de USB para a VM.

### Profile `bancada`: o Pi como rádio de rede

Na etapa 1 da bancada RF, o rádio da estação é um Raspberry Pi com um Si4463
(`azure-devops/task-bancada-e1-estacao.md`). O Si4463 transmite e recebe
bytes, não IQ; quem converte é o próprio `grs-sdr-sim`, rodando **no Pi** em
modo bancada (README do `grs-sdr-sim`, "Modo bancada"). Na estação ficam só
dois gateways, com o nome e o IP fixo do rádio:

```
                 estação (Docker)                        │          Raspberry Pi
grs-uplink ─:5559─▶ grs-bancada-gw (grs-iq-rx, .20) ─────▶│ :5559  sdr_sim VHF ─┐
demod VHF  ◀─:5556─        "                     ◀─IQ─────│ :5556               ├─ serviço do rádio ─ Si4463
sintetizador ─:5557─▶      "  ─tune host :5575──────────▶ │                     │
demod UHF  ◀─:5556─ grs-bancada-gw-uhf (grs-iq-rx-uhf) ◀──│ :5566  sdr_sim UHF ─┘
sintetizador UHF ─▶        "  ─tune host :5576──────────▶ │
```

- O gateway só repassa: o IQ com `zmq` direto, a `:5559` com prazo (duração
  da rajada + 7 s, menor que o `UPLINK_RADIO_TIMEOUT_S` do `grs-uplink`), e
  o `tune` numa porta do host, porque o sintetizador só publica na rede interna.
- **Pi fora do ar:** sem IQ do Pi há mais de 3 s, a `:5559` responde `error`
  na hora, com o motivo, e o TC volta à fila. O resto da estação segue de pé,
  e o gateway volta sozinho quando o IQ volta.
- **Medido em 24/11/2026**, com o rádio falso (`bench_radio_stub`) no Pi:
  - o beacon e o `0x10` chegaram ao banco a cada 20 s, com o `0x10` decodificado;
  - um Ping pela `:5559` deu `ack` em 0,46 s e o `ping_answer` no banco;
  - um Activate deu o `tc_feedback` pela UHF;
  - com o Pi parado, `error` em 0 s, e os 22 containers continuaram de pé.
- **Antes, confira os relógios.** O `uplink_transmissions` grava os horários
  do Pi, e o resto da estação usa o do PC. O Windows estava ~1,1 s atrás do
  NTP, e a VM do Docker Desktop andava ~4 % devagar com `clocksource=tsc`.
  A correção é `kernelCommandLine = clocksource=hyperv_clocksource_tsc_page`
  no `%USERPROFILE%\.wslconfig` e o Windows sincronizado por NTP.

**Por que o replay é um serviço à parte, e não o gravador publicando:** o
demodulador assina um nome só. Assinar dois (fonte + gravador) foi medido: com
um nome que não resolve na lista, o ZMQ não recebeu nada nem do outro — 0
lotes em 5 s, contra 146 sem ele. E o publicador do replay espera a inscrição
do demodulador (XPUB) em vez de uma pausa fixa: com a pausa, dois replays do
mesmo arquivo deram 13 e 9 pacotes; com a espera, a gravação ao vivo e três
replays deram 16, 16, 16 e 16.

## Decodificação: raw packets -> telemetria

```
mission_control.raw_packets ─▶ grs-telemetry-decoder ─▶ decoded_frames + fs2_<tipo>
   (os dois archivers)            NGHam -> FSat -> perfil        └─ API :5592 ─▶ painel (aba Telemetria)
```

O `grs-telemetry-decoder` fecha o caminho. Ele é um serviço só, nos mesmos profiles
dos archivers, para os dois rádios e para todos os tipos de pacote: cada tipo é um
arquivo lá dentro, e não um bloco.

- **Lê a tabela, não a :5558.** Uma fonte para os dois rádios. Se o decoder estiver
  fora, nada se perde. Reprocessar o histórico é o mesmo código do tempo real.
- **"Pendente" é o que ainda não tem linha decodificada, e não "id maior que o
  último".** Os archivers gravam em lote, e com os dois gravando juntos um id menor
  fica visível depois de um maior. Um cursor pularia esses pacotes sem erro. Detalhe
  em `repos/grs-telemetry-decoder/docs/schema-contract.md`.
- **Todo raw packet ganha um status.** Tipo conhecido ainda sem decoder fica como
  `not_implemented`, com o payload guardado.
- **Hoje decodifica o General Telemetry (`0x10`)**, que desce pelo UHF.
  - O simulador UHF passou a mandar um `0x10` em quadro NGHam de verdade
    (`--frame general-telemetry`, padrão no compose). **Um pacote novo por
    rajada:**
    - o relógio do satélite é o da máquina;
    - a página do log de dados conta as rajadas (1000, 1001, …);
    - temperaturas, bateria e painéis variam numa senoide de 5 min, e a
      corrente da bateria troca de sinal.

    É o que mostra, na aba Telemetria, que cada pacote foi decodificado e não
    é cópia do anterior. Com `--frame-timestamp` o pacote volta a ser fixo,
    para corrida reproduzível.
  - O VHF segue com o padrão `00 01 02 …`.

O enlace foi provado contra quadros do ar:

- **FS-1:** dois quadros reais, conferidos contra o `beacon.csv` do decoder oficial do
  SpaceLab.
- **FS-2:** um beacon real do GOLDS-UFSC. O Reed-Solomon do PyNGHam bate (0 correções).
- **Ponta a ponta:** `tests/test_telemetry_offline_e2e.py`, do IQ com ruído à
  telemetria, campo a campo, sem Docker.

```powershell
docker compose exec grs-telemetry-decoder python -m telemetry_decoder.main latest
docker compose exec grs-telemetry-decoder python -m telemetry_decoder.main stats
curl http://localhost:5592/api/telemetry/fs2/general_telemetry/latest
```

## Colisão de porta a observar

A :5555 (saída de bits do demodulador) é a **mesma** que o `grs-modulator`
(uplink) usa para o tópico `tx_data`. Subir RX e TX na mesma estação exige
realocar uma das pontas.

## Licenciamento

GPL v3 nos três adotados. Entram como **processos separados falando ZMQ**, sem
linkagem, o que tende a agregação e não a obra derivada. As nossas
modificações são GPL e vão junto — o que os forks públicos em `nanosat-gs` já
satisfazem.

O `service.c` do detector é exceção parcial: ele **linka** a biblioteca GPL no
mesmo binário, então é obra derivada e é GPL v3 também. Está no mesmo
repositório, sob a mesma licença, e o cabeçalho diz isso.

Confirmar com quem cuida disso antes de fechar qualquer distribuição da
estação.
