/**
 * Song Guesser Client Engine
 */

(function () {
    'use strict';

    var cfg = window.GAMEHUB_CONFIG || {};
    const mp = GameHub.multiplayer('song_guesser', {
        renderActions: true,
        fallbackInterval: 1000,
        syncInterval: 8000,
        heartbeatInterval: 30000,
        onPresence: syncSongOnlineStatus,
        onHeartbeat(reply, present) {
            if (reply.room_closed) return showRoomBrowser();
            if (!present && currentGameState) {
                syncSongOnlineStatus(currentGameState.players.filter(p => !(reply.offline || []).includes(p)));
            }
        }
    });
    let phaseKey = '';
    let readyTimer;
    let playbackTimer;
    var currentRoomCode = "";
    var myName = (window.GAMEHUB_USER && window.GAMEHUB_USER.username) || (cfg.user && cfg.user.username) || "";
    var isHost = false;
    var currentGameState = null;

    var audio = null;
    var timerInterval = null;
    var hasGuessed = false;
    var roomListTimer = null;
    var roomListPollingActive = false;
    var roomListListenersBound = false;
    var roomListInFlight = false;
    var lastLobbySig = "";

    function clearRoomListTimer() {
        if (roomListTimer) {
            clearInterval(roomListTimer);
            roomListTimer = null;
        }
    }

    function scheduleRoomListTimer() {
        if (!roomListPollingActive || document.hidden || currentRoomCode || roomListTimer) return;
        roomListTimer = setInterval(() => {
            if (!document.hidden && !currentRoomCode) loadRoomList(true);
        }, 3000);
    }

    function handleRoomListVisibilityChange() {
        if (document.hidden) {
            clearRoomListTimer();
            return;
        }
        if (roomListPollingActive && !currentRoomCode) {
            scheduleRoomListTimer();
            loadRoomList(true);
        }
    }

    function handleRoomListPageHide() {
        clearRoomListTimer();
    }

    function handleRoomListPageShow() {
        if (roomListPollingActive && !document.hidden && !currentRoomCode) {
            scheduleRoomListTimer();
            loadRoomList(true);
        }
    }

    function startRoomListPolling() {
        roomListPollingActive = true;
        if (!roomListListenersBound) {
            document.addEventListener('visibilitychange', handleRoomListVisibilityChange);
            window.addEventListener('pagehide', handleRoomListPageHide);
            window.addEventListener('pageshow', handleRoomListPageShow);
            roomListListenersBound = true;
        }
        scheduleRoomListTimer();
    }

    function stopRoomListPolling() {
        roomListPollingActive = false;
        clearRoomListTimer();
        if (roomListListenersBound) {
            document.removeEventListener('visibilitychange', handleRoomListVisibilityChange);
            window.removeEventListener('pagehide', handleRoomListPageHide);
            window.removeEventListener('pageshow', handleRoomListPageShow);
            roomListListenersBound = false;
        }
    }

    // Setup global AJAX timeout (8s)
    $.ajaxSetup({ timeout: 8000 });

    $(document).ready(function () {
        if (window.GAMEHUB_USER && window.GAMEHUB_USER.username) {
            myName = window.GAMEHUB_USER.username;
        }
        if ($('#game-audio').length === 0) {
            $('body').append('<audio id="game-audio" preload="auto" playsinline></audio>');
        }
        audio = document.getElementById('game-audio');

        $('.screen').hide();

        let hashRoom = window.location.hash ? window.location.hash.substring(1).toUpperCase().trim() : '';
        let savedRoom = sessionStorage.getItem('song_active_room') || '';

        if (hashRoom || savedRoom) {
            joinRoom(hashRoom || savedRoom);
        } else {
            showRoomBrowser();
        }

        $(document).on('click', '.gamehub-back-btn', () => sessionStorage.removeItem('song_active_room'));
    });

    function stopPhase() {
        clearInterval(timerInterval);
        clearTimeout(readyTimer);
        clearTimeout(playbackTimer);
        $(audio).off('.round');
        audio.pause();
        $('#audio-overlay').hide();
        $('.vinyl-container').removeClass('spinning');
        phaseKey = '';
    }

    function showRoomBrowser() {
        mp.stopWatching();
        stopPhase();
        currentRoomCode = '';
        currentGameState = null;
        lastLobbySig = '';
        sessionStorage.removeItem('song_active_room');
        window.location.hash = '';
        $('.screen').hide();
        $('#screen-room-browser').show();
        loadRoomList(false);
        startRoomListPolling();
    }

    function loadRoomList(silent) {
        if (roomListInFlight) return;
        if (!silent) {
            $('#song-room-list').html('<div class="room-list-loading">Lade Sessions...</div>');
        }
        roomListInFlight = true;
        $.get('/song-guesser/rooms', function (res) {
            if (!res.rooms || res.rooms.length === 0) {
                $('#song-room-list').html('<div style="text-align:center; padding:16px; color:#94a3b8; border:1.5px dashed rgba(255,255,255,0.2); border-radius:6px; font-size:0.85rem;">Keine aktiven Sessions.<br>Erstelle oben einen neuen Raum!</div>');
                return;
            }
            let html = '';
            res.rooms.forEach(r => {
                let isLobby = r.status === 'lobby';
                let statusClass = isLobby ? 'status-lobby' : 'status-playing';
                let statusText = isLobby ? 'LOBBY' : 'IN SPIEL';
                let btnText = isLobby ? 'BEITRETEN' : 'ZUSCHAUEN';
                html += `
                    <div class="room-item-row">
                        <div class="room-info">
                            <div class="room-code-title">
                                <span class="room-code">${r.room_code}</span>
                                <span class="room-status ${statusClass}">${statusText}</span>
                            </div>
                            <div class="room-meta">Host: <strong>${r.host_username || 'Unbekannt'}</strong> • ${r.player_count}/${window.GAME_CONFIG.max_players} Spieler</div>
                        </div>
                        <button onclick="joinRoom('${r.room_code}')" class="btn-action btn-room-join">${btnText}</button>
                    </div>
                `;
            });
            $('#song-room-list').html(html);
        }).fail(function () {
            if (!silent) {
                $('#song-room-list').html('<div style="text-align:center; padding:10px; color:#ef4444; font-size:0.85rem;">Fehler beim Laden der Räume.</div>');
            }
        }).always(function () {
            roomListInFlight = false;
        });
    }

    async function createRoom() {
        try {
            const reply = await mp.createRoom();
            if (!reply.room_code) throw new Error(reply.error);
            joinRoom(reply.room_code);
        } catch { showToast('Raum konnte nicht erstellt werden.'); }
    }

    function joinRoomByInput() {
        let code = $('#input-room-code').val().trim().toUpperCase();
        if (!code || code.length < 3) return alert("Gültigen Raumcode eingeben!");
        joinRoom(code);
    }

    var clockOffset = 0;

    function calibrateClock() {
        var startT = Date.now() / 1000;
        $.getJSON('/song-guesser/clock')
            .done(function (res) {
                if (res && typeof res.server_time === 'number') {
                    var endT = Date.now() / 1000;
                    var rtt = endT - startT;
                    clockOffset = res.server_time - (endT - (rtt / 2));
                    console.log('%c[SongGuesser ClockSync]', 'color: #38d9a9;', 'Calibrated offset:', clockOffset.toFixed(3), 's');
                }
            })
            .fail(function () {
                clockOffset = 0;
            });
    }

    async function action(name, data = {}) {
        const code = currentRoomCode;
        if (!code) return;
        try {
            const reply = await mp.action(code, name, data);
            if (reply.error) throw new Error(reply.error);
            return reply;
        } catch (error) {
            if (currentRoomCode === code) showToast(error.message || 'Verbindungsfehler');
        }
    }

    function serverNow() {
        return Date.now() / 1000 + clockOffset;
    }

    function forceAudioPlay() {
        const round = currentGameState?.round;
        if (!round || round.status !== 'playing' || serverNow() >= round.end_time) return;
        const key = phaseKey;
        // A newly attached source cannot reliably seek until its metadata has loaded.
        function alignPlayback() {
            if (phaseKey !== key || serverNow() >= round.end_time) return;
            const target = (round.current_song.offset || 0) + Math.max(0, serverNow() - round.start_time);
            if (Math.abs(audio.currentTime - target) > 0.2) audio.currentTime = target;
        }
        if (audio.readyState >= 1) alignPlayback();
        else $(audio).one('loadedmetadata.round', alignPlayback);
        $(audio).one('playing.round', alignPlayback);
        audio.play().then(() => {
            if (phaseKey === key) $('#audio-overlay').hide();
        }).catch(() => {
            if (phaseKey === key) $('#audio-overlay').css('display', 'flex');
        });
    }

    async function clickOption(id) {
        const round = currentGameState?.round;
        if (hasGuessed || round?.status !== 'playing' || serverNow() < round.start_time ||
            serverNow() >= round.end_time || !currentGameState.players.includes(myName)) return;
        const key = phaseKey;
        hasGuessed = true;
        $('.btn-option').prop('disabled', true);
        const reply = await action('submit_guess', { guess_id: id, round_id: round.id });
        if (key !== phaseKey) return;
        if (!reply) {
            hasGuessed = false;
            $('.btn-option').prop('disabled', false);
            return;
        }
        const btn = $(document.getElementById('btn-' + id));
        if (reply.result === 'correct') {
            btn.addClass('correct').append($('<div class="floating-points">').text('+ ' + reply.points));
            setTimeout(() => btn.find('.floating-points').remove(), 1500);
        } else if (reply.result === 'wrong') btn.addClass('wrong');
    }

    function joinRoom(code) {
        code = code.toUpperCase().trim();
        currentRoomCode = code;
        stopRoomListPolling();
        sessionStorage.setItem('song_active_room', code);
        window.location.hash = code;
        $('#song-lobby-code, .active-room-display').text(code);
        calibrateClock();
        mp.joinRoom(code).then(reply => {
            if (code !== currentRoomCode) return;
            if (reply.error) throw new Error(reply.error);
            mp.watchRoom(code, updateUI);
        }).catch(error => {
            if (code !== currentRoomCode) return;
            showToast(error.message);
            showRoomBrowser();
        });
    }

    function leaveGame() {
        const code = currentRoomCode;
        currentRoomCode = '';
        stopPhase();
        if (code) mp.leaveRoom(code).finally(showRoomBrowser);
        else showRoomBrowser();
    }

    function confirmLeaveGame() {
        if ($('#screen-game').is(':visible')) {
            if (confirm("Möchtest du das laufende Spiel wirklich verlassen?")) {
                leaveGame();
            }
        } else {
            leaveGame();
        }
    }

    function showToast(msg) {
        let container = $('#toast-container');
        if (container.length === 0) {
            container = $('<div id="toast-container" class="toast-container" aria-live="polite"></div>').appendTo('body');
        }
        let bubble = $('<div class="toast-bubble"></div>').text(msg);
        container.append(bubble);
        setTimeout(() => bubble.addClass('show'), 20);
        setTimeout(() => {
            bubble.removeClass('show');
            setTimeout(() => bubble.remove(), 250);
        }, 2200);
    }

    function copyRoomCode() {
        let code = currentRoomCode || $('#song-lobby-code').text() || $('.active-room-display').first().text() || '';
        code = code.replace(/[^A-Za-z0-9]/g, '').toUpperCase().trim();
        if (!code || code === '----') return;

        GameLobby.copyCode(code, () => showToast("Raumcode kopiert: " + code),
            () => showToast("Code: " + code));
    }

    async function startGame() {
        const selected = $('.playlist-card.selected').map(function () {
            return $(this).data('playlist') || $(this).text().trim();
        }).get();
        const saved = await action('update_settings', { key: 'playlists', value: selected.join(',') });
        if (saved) await action('start_game');
    }

    function resetGame() {
        if (isHost) action('reset_game');
    }

    function updateSetting(key, value) {
        if (isHost || key === 'playlists_open') action('update_settings', {key, value});
    }

    function togglePlaylist(el) {
        if (!isHost) {
            console.warn("[togglePlaylist] Blocked: current client is not host.");
            return;
        }
        $(el).toggleClass('selected');

        const selected = [];
        $('.playlist-card.selected').each(function () {
            selected.push($(this).data('playlist') || $(this).text().trim());
        });
        $('#pl-summary').text(selected.length > 0 ? selected.length + " AUSGEWÄHLT" : "ALLE (Standard)");
        updateSetting('playlists', selected.join(','));
    }

    function togglePlaylists(forceState, fromPusher) {
        const el = document.getElementById('playlist-container');
        const icon = document.getElementById('pl-icon');
        if (!el) return;

        let shouldOpen;
        if (typeof forceState === 'boolean') {
            shouldOpen = forceState;
        } else {
            shouldOpen = !el.classList.contains('open');
        }

        if (shouldOpen) {
            el.classList.add('open');
        } else {
            el.classList.remove('open');
        }

        if (icon) {
            icon.style.transform = shouldOpen ? "rotate(180deg)" : "rotate(0deg)";
        }

        if (!fromPusher && currentRoomCode) {
            updateSetting('playlists_open', shouldOpen);
        }
    }

    function updateUI(data) {
        if (!data) return;
        currentGameState = data;
        if (data.status === 'lobby' || data.status === 'finished') stopPhase();
        if (!myName && window.GAMEHUB_USER && window.GAMEHUB_USER.username) {
            myName = window.GAMEHUB_USER.username;
        }
        if (data.host) {
            isHost = Boolean(myName && data.host.trim().toLowerCase() === myName.trim().toLowerCase());
        }
        if (isHost) $('.host-only-btn').show(); else $('.host-only-btn').hide();

        if (data.status === 'lobby') {
            if ($('#screen-lobby').is(':hidden')) {
                $('.screen').hide();
                $('#screen-lobby').show();
            }
            if (audio) { audio.pause(); }
            renderLobby(data);
        }
        else if (data.status === 'finished') {
            if ($('#screen-result').is(':hidden')) {
                $('.screen').hide();
                $('#screen-result').show();
            }
            renderResult(data);
        }
        else {
            if ($('#screen-game').is(':hidden')) {
                $('.screen').hide();
                $('#screen-game').show();
            }
            renderGame(data);
        }
    }

    function renderLobby(data) {
        let sig = JSON.stringify([data.players, data.host, data.scores, data.settings, isHost]);
        if (sig === lastLobbySig && $('#player-list').children().length > 0) return;
        lastLobbySig = sig;

        const list = $('#player-list');
        list.empty();

        (data.players || []).forEach(p => {
            let classes = 'player-row';
            if (p === myName) classes += ' me';
            if (p === data.host) classes += ' host';

            list.append(`<div id="p-row-${p}" class="${classes}">
                <span>${p}</span>
                <span style="font-size:0.8rem;">${(data.scores && data.scores[p]) || 0} PTS</span>
            </div>`);
        });

        if (data.settings) {
            updateControlVisuals('ctrl-time', data.settings.time_per_song);
            updateControlVisuals('ctrl-count', data.settings.total_songs);

            const plNames = data.settings.playlists || [];
            $('.playlist-card').removeClass('selected');
            plNames.forEach(pl => {
                $(`.playlist-card[data-playlist="${pl}"]`).addClass('selected');
            });

            $('#pl-summary').text(plNames.length > 0 ? plNames.length + " AUSGEWÄHLT" : "ALLE (Standard)");

            if (typeof data.settings.playlists_open !== 'undefined') {
                togglePlaylists(data.settings.playlists_open, true);
            }
        }

        if (isHost) {
            $('#wait-msg').hide();
            $('.settings-panel').removeClass('read-only');
            const count = (data.players || []).length;
            const minPlayers = (window.GAME_CONFIG && window.GAME_CONFIG.min_players) || 2;
            if (count < minPlayers) {
                $('#btn-start').prop('disabled', true).css({ opacity: '0.5', cursor: 'not-allowed' }).text(`WARTE AUF MITSPIELER (MIN. ${minPlayers})`);
            } else {
                $('#btn-start').prop('disabled', false).css({ opacity: '1', cursor: 'pointer' }).text('SPIEL STARTEN');
            }
        } else {
            $('#wait-msg').show();
            $('.settings-panel').addClass('read-only');
        }
    }

    function renderGameLeaderboard(scores, players) {
        const board = $('#game-leaderboard');
        if (board.length === 0) return;

        let allNames = Array.from(new Set([...(players || []), ...Object.keys(scores || {})]));
        if (allNames.length === 0) {
            board.html('<div style="text-align:center; color:rgba(255,255,255,0.4); padding:10px; font-size:0.8rem;">Warte auf Punktestand...</div>');
            return;
        }

        let sorted = allNames.map(name => ({
            name: name,
            score: (scores && typeof scores[name] === 'number') ? scores[name] : 0
        }));
        sorted.sort((a, b) => b.score - a.score);

        board.empty();
        sorted.forEach((p, idx) => {
            let rank = idx + 1;
            let isMe = Boolean(myName && p.name.trim().toLowerCase() === myName.trim().toLowerCase());
            let medal = rank === 1 ? '🥇 ' : (rank === 2 ? '🥈 ' : (rank === 3 ? '🥉 ' : ''));

            board.append(`
                <div class="leaderboard-row ${isMe ? 'is-me' : ''}">
                    <div class="lb-player">
                        <span class="lb-rank">${rank}.</span>
                        <span class="lb-name">${medal}${p.name}</span>
                        ${isMe ? '<span class="lb-you-badge">DU</span>' : ''}
                    </div>
                    <div class="lb-score">
                        ${p.score} <span class="lb-pts">PTS</span>
                    </div>
                </div>
            `);
        });
    }

    function renderGame(data) {
        renderGameLeaderboard(data.scores || {}, data.players || []);

        if (data.round && data.settings) {
            let cur = data.round.number;
            let max = data.settings.total_songs;
            $('#round-counter').text(`ROUND ${cur} / ${max}`);
        }

        const round = data.round;
        if (!round?.current_song) return;
        const phase = data.status === 'reveal' ? 'reveal' : round.status;
        const key = [round.id, round.number, phase].join(':');
        if (phaseKey === key) {
            if (round.answered?.includes(myName)) {
                hasGuessed = true;
                $('.btn-option').prop('disabled', true);
            }
            return;
        }
        stopPhase();
        phaseKey = key;
        const song = round.current_song;
        const participant = data.players.includes(myName);
        hasGuessed = !participant || !!round.answered?.includes(myName);
        const container = $('#options-container').empty().removeClass('disabled');
        const label = $('#timer-display');
        let deadline;

        if (phase === 'preloading') {
            label.text('LADEN...');
            deadline = round.ready_deadline || serverNow() + 5;
            let sent = false;
            function ready() {
                if (sent || !participant || phaseKey !== key) return;
                sent = true;
                action('player_ready', {round_id: round.id});
            }
            $(audio).one('canplaythrough.round', ready);
            readyTimer = setTimeout(ready, 4000);
            audio.src = song.url;
            audio.load();
        } else {
            for (const opt of song.options) {
                const btn = $('<button>').addClass('btn-option').attr('id', 'btn-' + opt.id)
                    .attr('data-id', opt.id).text(opt.label).prop('disabled', true)
                    .on('click', () => clickOption(opt.id));
                if (phase === 'reveal') btn.addClass(String(opt.id) === String(round.reveal_answer) ? 'correct' : 'wrong');
                container.append(btn);
            }
            if (phase === 'reveal') {
                deadline = round.next_at || serverNow();
                if (round.preload_url) audio.src = round.preload_url;
            } else {
                deadline = round.end_time;
                if (audio.getAttribute('src') !== song.url) audio.src = song.url;
                playbackTimer = setTimeout(() => {
                    if (key !== phaseKey || serverNow() >= deadline) return;
                    $('.btn-option').prop('disabled', hasGuessed);
                    $('.vinyl-container').addClass('spinning');
                    forceAudioPlay();
                }, Math.max(0, (round.start_time - serverNow()) * 1000));
            }
        }

        // Deadlines come from the server. A second player can take over if the host disappears.
        let advancing = false;
        let retryAt = deadline;
        function tick() {
            const now = serverNow();
            const remaining = Math.max(0, Math.ceil(deadline - now));
            if (phase === 'playing') label.text('00:' + String(Math.min(song.duration, remaining)).padStart(2, '0'));
            if (phase === 'reveal') label.text((round.is_last_round ? 'FINALE: ' : 'NEXT: ') + remaining);
            if (now < deadline) return;
            if (phase === 'playing') {
                audio.pause();
                $('#audio-overlay').hide();
                $('.btn-option').prop('disabled', true);
                $('.vinyl-container').removeClass('spinning');
            }
            if (participant && !advancing && now >= retryAt + (isHost ? 0 : 1)) {
                advancing = true;
                retryAt = now + 2;
                action('advance', {round_id: round.id}).finally(() => { advancing = false; });
            }
        }
        timerInterval = setInterval(tick, 150);
        tick();
    }

    function renderResult(data) {
        if (audio) { audio.pause(); }
        $('.vinyl-container').removeClass('spinning');

        const board = $('#final-leaderboard');
        board.empty();

        let sortedPlayers = Object.keys(data.scores || {}).map(key => {
            return { name: key, score: data.scores[key] };
        });

        sortedPlayers.sort((a, b) => b.score - a.score);

        sortedPlayers.forEach((p, index) => {
            let rank = index + 1;
            let medal = "";
            if (rank === 1) medal = "🥇 ";
            if (rank === 2) medal = "🥈 ";
            if (rank === 3) medal = "🥉 ";

            let isMe = (p.name === myName);

            board.append(`
                <div class="leaderboard-row ${isMe ? 'is-me' : ''}">
                    <div class="lb-player">
                        <span class="lb-rank">${rank}.</span>
                        <span class="lb-name">${medal}${p.name}</span>
                        ${isMe ? '<span class="lb-you-badge">DU</span>' : ''}
                    </div>
                    <div class="lb-score">${p.score} <span class="lb-pts">PTS</span></div>
                </div>
            `);
        });
    }

    function updateControlVisuals(id, val) {
        $(`#${id} .control-opt`).removeClass('active');
        $(`#${id} .control-opt[data-val="${val}"]`).addClass('active');
    }

    function syncSongOnlineStatus(onlineList) {
        $('.player-row').each(function () {
            let row = $(this);
            let pName = row.data('player') || row.attr('id').replace('p-row-', '');
            if (pName && !onlineList.includes(pName)) {
                row.addClass('offline');
            } else if (pName) {
                row.removeClass('offline');
            }
        });
    }

    // Expose functions for inline HTML event handlers
    window.createRoom = createRoom;
    window.joinRoomByInput = joinRoomByInput;
    window.loadRoomList = loadRoomList;
    window.joinRoom = joinRoom;
    window.leaveGame = leaveGame;
    window.confirmLeaveGame = confirmLeaveGame;
    window.copyRoomCode = copyRoomCode;
    window.showToast = showToast;
    window.startGame = startGame;
    window.resetGame = resetGame;
    window.updateSetting = updateSetting;
    window.togglePlaylist = togglePlaylist;
    window.togglePlaylists = togglePlaylists;
    window.forceAudioPlay = forceAudioPlay;
    window.clickOption = clickOption;
})();
