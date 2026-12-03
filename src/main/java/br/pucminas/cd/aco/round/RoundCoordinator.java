package br.pucminas.cd.aco.round;

import br.pucminas.cd.aco.aco.BestTracker;
import br.pucminas.cd.aco.aco.Tour;
import br.pucminas.cd.aco.config.NodeConfig;
import br.pucminas.cd.aco.rpc.PeerNetwork;
import br.pucminas.cd.aco.util.Log;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.BooleanSupplier;

/**
 * Papel de líder: dispara rodadas (StartRound), espera os RoundDone dos nós vivos
 * e acompanha a melhor rota global. Só roda enquanto este nó for o líder eleito.
 *
 * <p>As rodadas são síncronas (barreira): a rodada k+1 só começa quando todos os participantes
 * vivos terminaram a k. Assim todos usam a mesma "geração" de feromônio, como no ACO sequencial.
 * Um participante que cai deixa de ser esperado; se ninguém responde, o timeout encerra a rodada.
 *
 * <p>Thread-safety: o laço roda numa thread dedicada; {@link #onRoundDone} chega pelos handlers gRPC
 * (e pelo trabalhador local) e acorda a espera pelo monitor de {@code this}. {@code done} é
 * concorrente porque é escrito pelos handlers e lido pelo laço.
 */
public final class RoundCoordinator implements RoundSink, AutoCloseable {
    /** Tempo máximo de uma rodada; protege o líder de esperar para sempre por um nó travado. */
    private static final long ROUND_TIMEOUT_MS = 30_000;
    /** Intervalo para reavaliar quem está vivo durante a espera (a queda não gera notificação). */
    private static final long POLL_MS = 500;

    private final NodeConfig cfg;
    private final PeerNetwork network;
    private final BestTracker best;
    private final BooleanSupplier isLeader;
    private final ExecutorService executor = Executors.newSingleThreadExecutor();
    private final AtomicBoolean running = new AtomicBoolean(false);
    private final AtomicBoolean finished = new AtomicBoolean(false);
    /** rodada -&gt; ids dos nós que já enviaram RoundDone. */
    private final Map<Integer, Set<Integer>> done = new ConcurrentHashMap<>();
    private RoundWorker worker;

    public RoundCoordinator(NodeConfig cfg, PeerNetwork network, BestTracker best, BooleanSupplier isLeader) {
        this.cfg = cfg;
        this.network = network;
        this.best = best;
        this.isLeader = isLeader;
    }

    /** Liga o trabalhador local (dependência circular líder &lt;-&gt; trabalhador no mesmo nó). */
    public void attach(RoundWorker worker) {
        this.worker = worker;
    }

    /** Chamado quando este nó vence a eleição. */
    public void onBecameLeader() {
        if (running.compareAndSet(false, true)) {
            executor.submit(this::loop);
        }
    }

    /**
     * Laço do líder: dispara rodadas até acabar ou perder a liderança.
     *
     * <p>Ao assumir, o líder primeiro <b>sincroniza</b> com o cluster ({@code FetchState} em todos):
     * fica com a réplica mais nova e com a maior rodada vista. Depois <b>retoma</b> essa rodada em vez
     * de pular para a seguinte — se o líder anterior caiu no meio dela, quem não terminou termina, e
     * quem já terminou só responde (o trabalhador deduplica). Antes, a rodada interrompida era pulada,
     * e um líder que reiniciava recomeçava da rodada 1 com a matriz inicial.
     */
    private void loop() {
        try {
            Thread.sleep(cfg.startDelayMs()); // dá tempo dos peers subirem / eleição estabilizar
            if (!isLeader.getAsBoolean()) return;
            worker.syncFromCluster();
            if (worker.lastRound() == 0) {
                // Cluster novo: em LAN os nós sobem em instantes diferentes. Depois da barreira,
                // sincroniza de novo (num reinício geral com checkpoint, os outros sabem a rodada).
                awaitAllPeers();
                worker.syncFromCluster();
            }
            int round = Math.max(1, worker.lastRound());
            if (round > 1) {
                Log.info("LÍDER: retomando da rodada %d (réplica %s)", round, worker.version());
            }
            long startedAt = System.nanoTime();
            int firstRound = round;
            double loggedRoute = Double.POSITIVE_INFINITY;
            while (isLeader.getAsBoolean() && round <= cfg.rounds()) {
                Set<Integer> participants = new HashSet<>(network.alivePeers());
                participants.add(cfg.nodeId());
                done.put(round, ConcurrentHashMap.newKeySet());
                Log.info("LÍDER: iniciando rodada %d/%d com nós %s", round, cfg.rounds(), participants);

                long version = worker.version().number();
                network.broadcastStartRound(round, version);
                worker.onStartRound(round, cfg.nodeId(), version);
                awaitRound(round, version, participants);

                Tour global = best.get();
                Log.info("LÍDER: rodada %d concluída; melhor global = %.0f",
                        round, global == null ? Double.NaN : global.length());
                // Só quando melhora (poucas linhas): o painel web (./tp painel) desenha esta rota.
                if (global != null && global.length() < loggedRoute) {
                    loggedRoute = global.length();
                    Log.info("LÍDER: nova melhor rota = %.0f %s", global.length(), Arrays.toString(global.cities()));
                }
                round++;
            }
            if (round > cfg.rounds()) {
                finished.set(true);
                long elapsedMs = (System.nanoTime() - startedAt) / 1_000_000;
                int count = round - firstRound;
                Log.info("LÍDER: %d rodada(s) em %d ms (%.1f ms/rodada); réplica final %s",
                        count, elapsedMs, count == 0 ? 0.0 : (double) elapsedMs / count, worker.version());
                Tour global = best.get();
                if (global == null) {
                    Log.info("FIM: nenhuma rota recebida");
                } else {
                    Log.info("FIM: melhor rota = %.0f %s", global.length(), Arrays.toString(global.cities()));
                }
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } finally {
            running.set(false);
        }
    }

    /** true depois que este nó, como líder, concluiu a última rodada. */
    public boolean isFinished() {
        return finished.get();
    }

    /**
     * Barreira de subida: antes da 1ª rodada, espera todos os peers configurados responderem um
     * heartbeat, até {@code PEER_WAIT_MS}. Sem isso, em máquinas físicas o primeiro nó a subir se
     * elege líder e começa as rodadas sozinho, enquanto os outros ainda estão iniciando.
     * {@code PEER_WAIT_MS=0} desliga (padrão em testes e no compose de uma máquina).
     */
    private void awaitAllPeers() throws InterruptedException {
        long waitMs = cfg.timeouts().peerWaitMs();
        if (waitMs <= 0) return;
        long deadline = System.currentTimeMillis() + waitMs;
        while (isLeader.getAsBoolean()) {
            List<Integer> missing = new ArrayList<>();
            for (int id : network.allPeers()) {
                if (!network.heartbeat(id)) missing.add(id);
            }
            if (missing.isEmpty()) {
                Log.info("LÍDER: todos os %d peers responderam; iniciando as rodadas", cfg.peers().size());
                return;
            }
            long left = deadline - System.currentTimeMillis();
            if (left <= 0) {
                Log.info("LÍDER: peers %s não responderam em %d ms; seguindo sem eles", missing, waitMs);
                return;
            }
            Log.info("LÍDER: aguardando peers %s subirem (%d ms restantes)", missing, left);
            Thread.sleep(Math.min(POLL_MS, left));
        }
    }

    @Override
    public void close() {
        executor.shutdownNow();
    }

    /** Espera RoundDone de todos os participantes que continuam vivos (ou timeout). */
    private void awaitRound(int round, long version, Set<Integer> participants) throws InterruptedException {
        long deadline = System.currentTimeMillis() + ROUND_TIMEOUT_MS;
        while (true) {
            Set<Integer> pending;
            synchronized (this) {
                pending = new HashSet<>(participants);
                pending.removeAll(done.getOrDefault(round, Set.of()));
                pending.retainAll(aliveWithSelf());
                if (pending.isEmpty() || !isLeader.getAsBoolean()) return;
                if (System.currentTimeMillis() >= deadline) break;
                wait(POLL_MS);
            }
            // Fora do lock: reenvia o StartRound a quem está pendente. Serve de sonda (o líder não
            // recebe heartbeat de ninguém; sem isso, um seguidor que morre depois do StartRound só é
            // notado 30 s depois) e entrega a rodada a quem perdeu o StartRound original: um nó que
            // acabou de voltar responde ao heartbeat, mas nunca mandaria RoundDone de uma rodada
            // que não recebeu. O trabalhador deduplica o reenvio.
            for (int id : pending) {
                if (id != cfg.nodeId()) network.startRound(id, round, version);
            }
        }
        Log.info("LÍDER: rodada %d encerrada por timeout", round);
    }

    private Set<Integer> aliveWithSelf() {
        Set<Integer> alive = new HashSet<>(network.alivePeers());
        alive.add(cfg.nodeId());
        return alive;
    }

    @Override
    public void onRoundDone(int round, int from, Tour tour) {
        done.computeIfAbsent(round, r -> ConcurrentHashMap.newKeySet()).add(from);
        best.offer(tour);
        synchronized (this) {
            notifyAll();
        }
    }
}
