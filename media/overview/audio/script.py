"""What each scene says, and the music under it. Times start with the scene.

Both versions of the film are lists of the same scenes, so a line is written,
spoken and captioned once. `timeline` places everything on one version.
"""

import json
from pathlib import Path
from typing import NamedTuple


class Line(NamedTuple):
    """One sentence: start, latest end, and its phrases in each language."""

    start: float
    end: float
    english: list[str]
    italian: list[str]


class Scene(NamedTuple):
    """`chords` starts each chord, bass note first. `beat` is when drums play."""

    lines: list[Line]
    chords: list[tuple[float, list[int]]]
    beat: list[tuple[float, float]] = []


# Tension in D minor, home in F major.
F = [41, 53, 57, 60, 65]
C = [36, 52, 55, 60, 67]
C_E = [40, 52, 55, 60, 67]
DM = [38, 53, 57, 62, 65]
BB = [34, 53, 58, 62, 65]
GM = [43, 55, 58, 62]
DARK = [38, 50, 53, 57]
FEAR = [38, 50, 53, 56]

# fmt: off
SCENES = {
    "stack": Scene(
        [Line(0.16, 3.8, ["Host the agents, API, and console yourself."], ["Agenti, API e console sui tuoi server."])],
        [(0,F),(2,C_E)], [(0,4)]),
    "extensions": Scene(
        [Line(0.16, 2.4, ["Give each plugin its own license."], ["Ogni plugin ha la sua licenza."]),
         Line(2.5, 4.93, ["Roll back a failed update."], ["Annulla un aggiornamento fallito."])],
        [(0,DM),(2,BB),(3.5,DARK)], [(0,5)]),
    "checklist": Scene(
        [Line(0.15, 1.94, ["Load skills on demand."], ["Carica le skill su richiesta."]),
         Line(2.03, 3.98, ["Test changes before publishing."], ["Verificale prima di pubblicarle."])],
        [(0,GM),(1.5,DM),(2.8,F)], [(0,4)]),
    "dispatch": Scene(
        [Line(0.15, 2.26, ["Run a crew in parallel,"], ["Esegui i compiti in parallelo"]),
         Line(2.37, 4.92, ["or let agents bid for the job."], ["o fai competere gli agenti per il lavoro."])],
        [(0,F),(2.25,BB),(3.5,C)], [(0,5)]),
    "forecast": Scene(
        [Line(0.15, 2.6, ["Choose from over twenty agentic patterns."], ["Scegli fra oltre venti pattern."]),
         Line(2.83, 5.87, ["Simulate delivery dates before you ship."], ["Simula i tempi di consegna prima di spedire."])],
        [(0,DM),(2.75,GM),(4.5,BB)], [(0,6)]),
    "stall": Scene(
        [Line(0.18, 3.87, ["If the same check keeps failing, stop and ask for help."], ["Se l’errore si ripete, fermati e chiedi aiuto."])],
        [(0,DARK),(2.24,FEAR)], [(0,2.24)]),
    "isolation": Scene(
        [Line(0.18, 2.52, ["Separate graph, cache and queue."], ["Separa grafo, cache e coda."]),
         Line(2.73, 4.94, ["Keep tenants’ data apart."], ["Isola i dati dei clienti."])],
        [(0,F),(2.65,BB),(4,C)], [(0,5)]),
    "spend": Scene(
        [Line(0.17, 2.46, ["Match the model to the task."], ["Scegli il modello in base al compito."]),
         Line(2.58, 5.76, ["Stop a run when it goes over budget."], ["Ferma l’esecuzione se supera il budget."])],
        [(0,GM),(2.5,C_E),(4.5,DARK)], [(0,4.5)]),
    "steer": Scene(
        [Line(0.18, 2.4, ["Change the request mid-run."], ["Cambia richiesta durante l’esecuzione."]),
         Line(2.51, 4.92, ["Approve the refund yourself."], ["Approva tu il rimborso."])],
        [(0,DM),(2,GM),(3.6,BB)], [(0,5)]),
    "monitor": Scene(
        [Line(0.15, 3.84, ["Trace every cost and catch drops in quality."], ["Traccia i costi e rileva i cali di qualità."])],
        [(0,F),(1.85,BB),(3,C)], [(0,4)]),
    "exposure": Scene(
        [Line(.21, 2.85, ["A thousand users. One new release."], ["Mille utenti. Un nuovo rilascio."]),
         Line(3, 5.84, ["Only a hundred can try it first."], ["Solo cento possono provarlo per primi."])],
        [(0, DARK), (3, BB)]),
    "auction": Scene(
        [Line(.25, 4.12, ["In this simulation, three agents bid for the job."], ["Nella simulazione tre agenti si candidano."]),
         Line(4.32, 7.87, ["BaselithCore weighs their skills and workload."], ["BaselithCore valuta competenze e carico di lavoro."])],
        [(0, DM), (2, GM), (4.25, F), (6.25, C_E)], [(0, 8)]),
    "simulate": Scene(
        [Line(.23, 3.13, ["A world model simulates the full rollout."], ["Un modello simula il rilascio completo."]),
         Line(3.27, 5.83, ["That’s ten times the limit."], ["Dieci volte il limite."])],
        [(0, GM), (1.5, DARK), (3.2, FEAR)], [(0, 3.25)]),
    "verify": Scene(
        [Line(.27, 4.33, ["The verifier sees the same failure three times."], ["Il verificatore rileva tre volte lo stesso errore."]),
         Line(4.62, 7.82, ["The loop stops and asks for review."], ["Il ciclo si ferma e chiede una revisione."])],
        [(0, DARK), (2, FEAR), (3.5, DARK), (4.6, [38,50,53])], [(0, 4.5)]),
    "branch": Scene(
        [Line(.25, 3.68, ["Fork the saved plan and try a five percent pilot."], ["Riparti dal piano salvato e prova sul 5%."]),
         Line(4.05, 7.68, ["Fifty users. This plan passes."], ["Cinquanta utenti. Il piano supera la verifica."])],
        [(0, GM), (1.5, BB), (3.75, C), (5.25, F)], [(1.5, 8)]),
    "skill": Scene(
        [Line(.23, 3.26, ["Now test two edits to the release checklist."], ["Ora verifichiamo due modifiche alla checklist."]),
         Line(3.48, 6.23, ["The first drops a required step."], ["La prima omette un passo obbligatorio."]),
         Line(6.52, 9.84, ["The second covers all four, so it’s published."], ["La seconda li copre tutti e viene pubblicata."])],
        [(0, F), (2, C_E), (3.5, DARK), (5.5, GM), (6.5, BB), (8, C)], [(0, 3.5), (6.5, 10)]),
    "rerun": Scene(
        [Line(.25, 3.25, ["What if the pilot grows to twenty percent?"], ["E se il test passasse al 20%?"]),
         Line(3.54, 5.86, ["Two hundred users. Too many."], ["Duecento utenti. Troppi."])],
        [(0, GM), (2, DM), (3.5, FEAR), (5, C)], [(0, 3.5)]),
    "tryRelease": Scene(
        [Line(.45, 2.6, ["Try it with BaselithCore."], ["Prova con BaselithCore."]),
         Line(2.84, 5.54, ["No model key. No live deployment."], ["Senza chiavi né rilasci reali."])],
        [(0, F), (2, BB), (3.5, [41,53,57,60,65,69])], [(0,4)]),
    "hook": Scene(
        [Line(0.25, 4.85, ["Your agent crashed mid-order, started again,", "and the customer paid twice."],
              ["L'agente cade a metà ordine, riparte", "e il cliente paga due volte."])],
        [(0, DARK)]),
    "reveal": Scene(
        [Line(0.35, 3.80, ["BaselithCore is an open source framework for AI agents."],
              ["BaselithCore è un framework open source per agenti AI."])],
        [(0, [34, 53, 57, 62]), (1.5, F), (2.75, C)]),
    "architecture": Scene(
        [Line(0.30, 3.35, ["Your plugins, one core, and the stack you already run."],
              ["I tuoi plugin, un core e l'infrastruttura che hai già."]),
         Line(3.55, 6.95, ["Each run is checked on the way in, and again on the way out."],
              ["Ogni esecuzione è controllata in ingresso e in uscita."])],
        [(0, F), (2, C_E), (3.5, DM), (5.5, BB)], [(0, 7)]),
    "plugin": Scene(
        [Line(0.35, 3.65, ["A plugin adds agents, routes, tools, and screens."],
              ["Un plugin aggiunge agenti, rotte, tool e schermate."]),
         Line(3.95, 6.55, ["Change a signed plugin, and it will not load."],
              ["Modifica un plugin firmato, e non verrà caricato."]),
         Line(6.95, 8.90, ["And it keeps its own license."], ["E mantiene la sua licenza."])],
        [(0, F), (2, C), (3.75, DARK), (5.5, FEAR), (6.75, BB), (8, C)], [(0, 5.5), (7, 9)]),
    "protocols": Scene(
        [Line(0.35, 4.75, ["Agents reach tools over MCP,", "and each other over A2A."],
              ["Gli agenti usano i tool con MCP", "e si parlano tra loro con A2A."])],
        [(0, F), (2, C_E), (3.25, BB), (4.25, C)], [(0, 5)]),
    "workflow": Scene(
        [Line(0.40, 3.85, ["One workflow file, and four ways to start it."],
              ["Un file di workflow, quattro modi per avviarlo."])],
        [(0, F), (2, BB), (3, C)], [(0, 4)]),
    "patterns": Scene(
        [Line(0.40, 3.75, ["More than twenty agentic patterns, ready to import."],
              ["Oltre venti agentic pattern, pronti da importare."]),
         Line(4.20, 7.80, ["This one scores every option, and follows the best."],
              ["Questo valuta ogni opzione e segue la migliore."])],
        [(0, F), (2, DM), (4, BB), (6, C)], [(0, 8)]),
    "team": Scene(
        [Line(0.30, 4.75, ["Describe your agents, give each one a task,", "and run them as a crew."],
              ["Descrivi gli agenti, dai a ognuno un compito", "e falli lavorare in squadra."])],
        [(0, F), (2, C_E), (4, C)], [(0, 5)]),
    "memory": Scene(
        [Line(0.35, 4.80, ["Memory has three tiers.", "What matters moves down, and comes back when you ask."],
              ["La memoria ha tre livelli.", "Ciò che conta scende, e torna quando lo chiedi."])],
        [(0, DM), (2, BB), (4, C)], [(0, 5)]),
    "search": Scene(
        [Line(0.35, 3.85, ["Answers come from your documents, and cite the source."],
              ["Le risposte vengono dai tuoi documenti e citano la fonte."])],
        [(0, GM), (1.5, DM), (2.5, BB), (3.25, C)], [(0, 4)]),
    "storage": Scene(
        [Line(0.35, 3.15, ["Graph, cache, and queue each get a tier."], ["Grafo, cache e coda: un livello ciascuno."]),
         Line(3.45, 5.85, ["And each tenant's data stays apart."], ["E i dati di ogni tenant restano separati."])],
        [(0, F), (2, GM), (3.25, BB), (5, C)], [(0, 6)]),
    "crash": Scene(
        [Line(0.40, 3.30, ["Now, kill the process in the middle of an order."],
              ["Ora interrompi il processo a metà di un ordine."]),
         Line(3.75, 6.90, ["A new one resumes.", "The card is charged once."],
              ["Uno nuovo riprende.", "La carta è addebitata una volta."])],
        [(0, [38, 50, 53, 57, 62]), (2, [38, 50, 53]), (3.5, [34, 53, 58, 62]), (4.5, C), (5.25, F)],
        [(0, 2), (4.5, 7)]),
    "fork": Scene(
        [Line(0.35, 3.80, ["Rewind a finished run, and try another way."],
              ["Riavvolgi un'esecuzione e prova un'altra strada."])],
        [(0, GM), (1.5, DM), (3, BB)], [(0, 4)]),
    "models": Scene(
        [Line(0.30, 3.80, ["If your model goes down, the next one answers."],
              ["Se il modello non risponde, tocca al successivo."])],
        [(0, GM), (0.75, FEAR), (1.5, BB), (2.5, F), (3.25, C)], [(0, 0.75), (1.5, 4)]),
    "budget": Scene(
        [Line(0.35, 3.80, ["If a run goes over its budget, it stops."],
              ["Se un'esecuzione supera il budget, si ferma."])],
        [(0, GM), (1, [44, 56, 59, 63]), (2, [38, 50, 53]), (2.5, [38, 53, 57, 62])], [(0, 2), (3, 4)]),
    "approval": Scene(
        [Line(0.35, 2.80, ["A risky action waits for a person."], ["Un'azione rischiosa aspetta una persona."]),
         Line(3.05, 4.85, ["Say yes, and it carries on."], ["Dai l'ok, e prosegue."])],
        [(0, [36, 52, 55, 60]), (0.75, [38, 50, 57]), (3, BB), (4, C)], [(0, 0.75), (3, 5)]),
    "mandate": Scene(
        [Line(0.35, 3.80, ["An agent can pay only what you signed for."],
              ["Un agente può pagare solo quanto hai firmato."])],
        [(0, BB), (1.25, FEAR), (2.5, C)], [(0, 1.25), (2, 4)]),
    "injection": Scene(
        [Line(0.40, 3.90, ["What a tool returns is only data.", "Hidden orders get flagged."],
              ["L'output di un tool è solo un dato.", "Gli ordini nascosti si notano."])],
        [(0, [38, 53, 57, 62]), (2, [34, 53, 58, 62])], [(0, 4)]),
    "evidence": Scene(
        [Line(0.35, 2.75, ["Edit the audit log, and it shows."], ["Altera il registro, e si vede."]),
         Line(3.05, 5.85, ["The deadlines of four EU laws are tracked too."],
              ["Segue anche le scadenze di quattro leggi UE."])],
        [(0, DM), (1.5, FEAR), (3, BB), (4.5, F), (5.25, C)], [(0, 1.5), (3, 6)]),
    "trace": Scene(
        [Line(0.35, 3.85, ["Every step is traced, with what it cost."], ["Ogni passo è tracciato, con il suo costo."])],
        [(0, F), (2, BB), (3, C)], [(0, 4)]),
    "promote": Scene(
        [Line(0.35, 3.85, ["A real run becomes a test for the next version."],
              ["Un'esecuzione reale diventa un test per la prossima."])],
        [(0, DM), (1.25, BB), (2.75, DARK), (3.25, C)], [(0, 4)]),
    "proof": Scene(
        [Line(0.20, 2.95, ["More than twenty-three thousand tests stand behind it."],
              ["Lo sostengono oltre ventitremila test."])],
        [(0, [36, 55, 60, 64, 67]), (2, [36, 55, 60, 64, 70])], [(0.5, 3)]),
    "invite": Scene(
        [Line(0.75, 4.00, ["BaselithCore.", "Install it, and try to break it."],
              ["BaselithCore.", "Installalo, e prova a romperlo."])],
        [(0.5, [41, 53, 57, 60, 65, 69]), (2.5, BB), (3.5, [41, 53, 57, 60, 65, 69])], [(1, 4)]),
}
# fmt: on


def spoken(line: Line) -> str:
    return " ".join(line.english)


def recording(scene: str, index: int) -> str:
    return f"{scene}-{index}.wav"


def timeline(cut: str) -> dict:
    """The timing written by cues.mjs, with this script placed on it."""
    sheet = json.loads((Path(__file__).parent / f"{cut}.json").read_text())
    sheet["at"] = {name: start for name, start, _ in sheet["shots"]}
    placed = [(start, SCENES[name], name) for name, start, _ in sheet["shots"]]
    sheet["lines"] = [
        (at + line.start, line, recording(name, i))
        for at, scene, name in placed
        for i, line in enumerate(scene.lines)
    ]
    sheet["chords"] = [
        (at + start, notes) for at, scene, _ in placed for start, notes in scene.chords
    ]
    sheet["beat"] = [(at + a, at + b) for at, scene, _ in placed for a, b in scene.beat]
    return sheet
