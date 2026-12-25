// https://apexcharts.com/javascript-chart-demos/line-charts/zoomable-timeseries/
// Farben kommen aus den Variablen des gewählten Designs (dark-theme.css / light-theme.css),
// damit Diagramme dieselben, auf Kontrast geprüften Werte wie die Seite verwenden.
function cssVar(name, fallback) {
    var value = '';
    try { value = getComputedStyle(document.documentElement).getPropertyValue(name); } catch (error) { }
    value = (value || '').trim();
    return value || fallback;
}
var options = {
    series: [],
    theme: { mode: designDark ? 'dark' : 'light' },
    chart: {
        type: 'area',
        background: 'transparent',
        stacked: false,
        height: 490,
        zoom: {
            type: 'x',
            enabled: true,
            autoScaleYaxis: true
        },
        toolbar: {
            show: true,
            tools: {
                download: true,
                selection: true,
                zoom: true,
                zoomin: true,
                zoomout: true,
                pan: true,
                reset: true
            }
        },
        foreColor: cssVar('--text-muted', designDark ? '#a3a9c4' : '#4b5168')
    },
    grid: {
        borderColor: designDark ? '#1a1c2b' : '#d3d8e4',
        strokeDashArray: 3,
        xaxis: {
            lines: {
                show: true
            }
        },
        yaxis: {
            lines: {
                show: true
            }
        }
    },
    dataLabels: {
        enabled: false
    },
    stroke: {
        curve: 'smooth',
        width: 3
    },
    markers: {
        size: 0,
        hover: {
            size: 6
        }
    },
    // Der Titel steht als HTML (#chart-heading) über dem Diagramm und bricht um.
    title: {
        text: undefined
    },
    // Overridden per-view in getStreamerData() to match whichever single series is shown.
    colors: [designDark ? "#00ffaa" : "#006a45"],
    fill: {
        type: 'gradient',
        gradient: {
            shadeIntensity: 1,
            inverseColors: false,
            opacityFrom: 0.4,
            opacityTo: 0.02,
            stops: [0, 90, 100]
        },
    },
    // Overridden per-view in getStreamerData() - only one series (points or
    // streak) is ever shown at a time, so only one y-axis is ever needed.
    // Kept as an array so it stays the same shape as the updateOptions payload.
    yaxis: [{
        title: {
            text: 'Kanalpunkte',
            style: {
                color: cssVar('--text-muted', '#a3a9c4')
            }
        },
    }],
    xaxis: {
        type: 'datetime',
        labels: {
            datetimeUTC: false
        },
        axisBorder: {
            color: '#1a1c2b'
        },
        axisTicks: {
            color: '#1a1c2b'
        }
    },
    tooltip: {
        theme: designDark ? 'dark' : 'light',
        shared: false,
        x: {
            show: true,
            format: 'HH:mm:ss dd MMM',
        },
        // Anything thrown in here means ApexCharts renders no tooltip at all,
        // so every lookup is guarded rather than assumed to be present.
        custom: ({
            series,
            seriesIndex,
            dataPointIndex,
            w
        }) => {
            var seriesName = (w.globals.seriesNames || [])[seriesIndex] || '';
            var value = (series[seriesIndex] || [])[dataPointIndex];
            var hidePoints = typeof guestView !== 'undefined' && !guestView.points && seriesName !== 'Watch Streak';
            if (hidePoints) { value = 'Verlauf'; }
            var isStreak = seriesName === 'Watch Streak';
            var label = isStreak ? 'Streak-Tag' : 'Punkte';
            var extraRow = '';
            if (!isStreak) {
                var reason = ((w.globals.seriesZ || [])[seriesIndex] || [])[dataPointIndex];
                extraRow = `<br><span class="apexcharts-tooltip-text-label"><b>Grund</b>: <span style="color: ${cssVar('--accent-cyan', designDark ? '#00f0ff' : '#00668f')};">${reason ? reason : 'Unbekannt'}</span></span>`;
            }
            return (`<div class="apexcharts-active" style="padding: 10px; border-radius: 4px; border: 1px solid ${designDark ? '#222538' : '#d3d8e4'};">
                <div class="apexcharts-tooltip-title" style="font-weight: bold; color: ${cssVar('--accent', designDark ? '#00ffaa' : '#006a45')}; font-family: Rajdhani, sans-serif; margin-bottom: 5px;">${seriesName}</div>
                <div class="apexcharts-tooltip-series-group apexcharts-active" style="order: 1; display: flex; padding-bottom: 0px !important;">
                    <div class="apexcharts-tooltip-text">
                        <div class="apexcharts-tooltip-y-group" style="font-family: Inter, sans-serif;">
                            <span class="apexcharts-tooltip-text-label">${hidePoints ? '<b>Verlauf</b> (relativ)' : '<b>' + label + '</b>: <span style="color: ' + (designDark ? '#fff' : '#1d2233') + ';">' + value + '</span>'}</span>${extraRow}
                        </div>
                    </div>
                </div>
                </div>`)
        }
    },
    noData: {
        text: (typeof guestHideChannels !== 'undefined' && guestHideChannels) ? 'Bitte anmelden' : 'Wird geladen ...',
        style: {
            color: cssVar('--text-muted', '#a3a9c4'),
            fontSize: '14px',
            fontFamily: 'Inter, sans-serif'
        }
    }
};

var chart = new ApexCharts(document.querySelector("#chart"), options);
var currentStreamer = null;
var annotations = [];

var streamersList = [];
var sortBy = "Name aufsteigend";
var sortField = 'name';

var startDate = new Date();
startDate.setDate(startDate.getDate() - daysAgo);
var endDate = new Date();

// Log states made global for unified mobile/desktop log polling control
var isLogCheckboxChecked = false;
var lastReceivedLogIndex = 0;

var logPaused = false;
var logStarted = false;
var logTimer = null;
var logBufferLimit = 200000;

function scheduleLog() {
    clearTimeout(logTimer);
    if (isLogCheckboxChecked && !logPaused) {
        logTimer = setTimeout(getLog, logPollInterval);
    }
}

function getLog() {
    if (!isLogCheckboxChecked || logPaused) return;
    $.get('/log', { lastIndex: lastReceivedLogIndex, tailBytes: 65536 }, function (data, status, xhr) {
        var position = parseInt(xhr.getResponseHeader('X-Log-Position'));
        if (!isNaN(position)) lastReceivedLogIndex = position;
        if (data && data.length) {
            var node = $("#log-content");
            if (!logStarted) {
                node.text('');
                logStarted = true;
            }
            var text = node.text() + data;
            if (text.length > logBufferLimit) text = text.slice(text.length - logBufferLimit);
            node.text(text);
            node.scrollTop(node[0].scrollHeight);
        }
        scheduleLog();
    }).fail(function (xhr) {
        if (xhr.status === 404 && xhr.getResponseHeader('X-Log-Unavailable')) return;
        scheduleLog();
    });
}

function toggleLogPause() {
    logPaused = !logPaused;
    $('.log-pause-label').text(logPaused ? 'Weiter' : 'Pause');
    $('.log-pause-icon').toggleClass('fa-pause', !logPaused).toggleClass('fa-play', logPaused);
    if (!logPaused) getLog();
}

// Mobile Navigation Toggles
// Der aktive Bereich steht als einfacher Anker in der Adresse (#drops, #uebersicht,
// #logs, #kanaele; Diagramm ohne Anker), damit Neuladen und Zurueck-Taste ihn behalten.
var MOBILE_ANCHORS = { streamers: 'kanaele', drops: 'drops', overview: 'uebersicht', logs: 'logs', chart: '' };

function currentAnchor() {
    var found = /^#([a-z]+)$/.exec(window.location.hash || '');
    return found ? found[1] : '';
}

function setAnchor(name) {
    var want = name ? '#' + name : '';
    if ((window.location.hash || '') === want) return;
    try {
        history.pushState(null, '', window.location.pathname + window.location.search + want);
    } catch (error) { }
}

// Bereich bestimmen: zuerst der Anker, ohne Anker der zuletzt gemerkte Bereich.
// has(name) sagt, ob es den Bereich fuer diesen Besucher gibt (Gast, Logs aus).
function pickArea(anchor, stored, has) {
    var area = '';
    Object.keys(MOBILE_ANCHORS).forEach(function (key) {
        if (anchor && MOBILE_ANCHORS[key] === anchor) area = key;
    });
    if (!area && !anchor && stored && MOBILE_ANCHORS[stored] !== undefined) area = stored;
    if (!area || (area !== 'chart' && !has(area))) area = 'chart';
    return area;
}

function rememberArea(name) {
    try { localStorage.setItem('dashboardArea', name); } catch (error) { }
}

function isMobileLayout() {
    return !!(window.matchMedia && window.matchMedia('(max-width: 768px)').matches);
}

function switchMobileTab(tabName, btn, fromAnchor) {
    if (!fromAnchor) setAnchor(MOBILE_ANCHORS[tabName] || '');
    rememberArea(tabName);
    $('.mobile-nav-btn').removeClass('is-active');
    $(btn).addClass('is-active');

    $('#chart-panel').removeClass('mobile-show');
    $('#streamers-sidebar-panel').removeClass('mobile-show');
    $('#log-panel').removeClass('mobile-show');
    $('#drops-panel').removeClass('mobile-show');
    $('#overview-panel').removeClass('mobile-show');

    if (tabName === 'logs' || tabName === 'drops' || tabName === 'overview') {
        $('.hud-layout').hide();
        $('.hud-toolbar').hide();
        if (tabName === 'logs') {
            $('#watching-box').hide();
            $('#log-panel').addClass('mobile-show');
            if (!isLogCheckboxChecked) {
                isLogCheckboxChecked = true;
                getLog();
            }
        } else if (tabName === 'overview') {
            $('#watching-box').hide();
            $('#overview-panel').addClass('mobile-show');
            loadOverview();
        } else {
            $('#watching-box').show();
            $('#drops-panel').addClass('mobile-show');
            loadDrops();
        }
    } else {
        $('.hud-layout').show();
        $('.hud-toolbar').show();
        $('#watching-box').show();

        if (tabName === 'chart') {
            $('#chart-panel').addClass('mobile-show');
        } else if (tabName === 'streamers') {
            $('#streamers-sidebar-panel').addClass('mobile-show');
        }

        isLogCheckboxChecked = $('#log').prop('checked');
    }
}

$(document).ready(function () {
    // Sync initial state of the global variable with the desktop checkbox
    isLogCheckboxChecked = $('#log').prop('checked');

    chart.render();

    if (!localStorage.getItem("annotations")) localStorage.setItem("annotations", true);
    if (!localStorage.getItem("sort-by")) localStorage.setItem("sort-by", "Name aufsteigend");

    // Restore settings from localStorage on page load
    $('#annotations').prop("checked", localStorage.getItem("annotations") === "true");

    // Handle the annotation toggle click event
    $('#annotations').click(() => {
        var isChecked = $('#annotations').prop("checked");
        localStorage.setItem("annotations", isChecked);
        updateAnnotations();
    });

    $('#startDate').val(formatDate(startDate));
    $('#endDate').val(formatDate(endDate));

    sortBy = normalizeSort(localStorage.getItem("sort-by") || 'Name aufsteigend');
    if (typeof guestView !== 'undefined' && ((!guestView.points && sortBy.includes('Punkte')) || (!guestView.streaks && sortBy.includes('Streak')))) sortBy = 'Name aufsteigend';
    sortField = sortFieldFor(sortBy);
    $('#sorting-by').text(sortBy);
    getStreamers();

    updateAnnotations();

    // Retrieve log checkbox state from localStorage and update UI accordingly
    var logCheckboxState = localStorage.getItem('logCheckboxState');
    $('#log').prop('checked', logCheckboxState === 'true');
    if (logCheckboxState === 'true') {
        isLogCheckboxChecked = true;
        $('#log-box').show();
        // Start continuously updating the log content
        getLog();
    }

    // Handle the log checkbox change event
    $('#log').change(function () {
        isLogCheckboxChecked = $(this).prop('checked');
        localStorage.setItem('logCheckboxState', isLogCheckboxChecked);

        if (isLogCheckboxChecked) {
            $('#log-box').show();
            getLog();
        } else {
            $('#log-box').hide();
        }
    });
});

function formatDate(date) {
    var d = new Date(date),
        month = '' + (d.getMonth() + 1),
        day = '' + d.getDate(),
        year = d.getFullYear();

    if (month.length < 2) month = '0' + month;
    if (day.length < 2) day = '0' + day;

    return [year, month, day].join('-');
}

function changeStreamer(streamer, index, auto) {
    $("li").removeClass("is-active")
    $("li").eq(index - 1).addClass('is-active');
    currentStreamer = streamer;

    // Chart title is set in getStreamerData() - it depends on which series
    // (points vs streak) is currently being shown, not just the streamer name.

    // Save the selected streamer in localStorage
    localStorage.setItem("selectedStreamer", currentStreamer);

    getStreamerData(streamer);

    // Dynamic Mobile UX: Automatically switch back to Chart tab when a streamer is selected
    // (nicht beim automatischen Wiederherstellen nach dem Neuladen, sonst geht der gemerkte Bereich verloren)
    if (!auto && $(window).width() <= 768) {
        switchMobileTab('chart', document.getElementById('btn-tab-chart'));
    }
}

var NO_DATA_TEXT = 'Noch keine Daten';

function formatDateTime(ms) {
    var d = new Date(ms);
    if (isNaN(d.getTime())) return '';
    var pad = function (n) { return n < 10 ? '0' + n : '' + n; };
    return pad(d.getDate()) + '.' + pad(d.getMonth() + 1) + '.' + d.getFullYear() + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}

function setChartNote(text) {
    var note = $('#chart-note');
    if (text) { note.text(text).show(); } else { note.hide().text(''); }
}

function setChartHeading(isStreakView, displayName) {
    $('#chart-heading-title').text(isStreakView ? 'Watch Streak' : 'Kanalpunkte');
    $('#chart-heading-name').text(displayName || '');
}

function getStreamerData(streamer) {
    if (currentStreamer == streamer) {
        $.getJSON(`./json/${streamer}`, {
            startDate: formatDate(startDate),
            endDate: formatDate(endDate)
        }, function (response) {
            // Only one series (and matching y-axis) shown at a time - showing points
            // and streak together made both harder to read (wildly different scales).
            // Everything goes through a SINGLE updateOptions call including series:
            // calling updateOptions and updateSeries back to back kicks off two
            // overlapping re-renders, which left the chart without working hover.
            // No per-series `type` either - that silently switches ApexCharts into
            // mixed/combo mode, which changes how tooltips are handled.
            var isStreakView = sortField === 'watch_streak_days';
            var displayName = streamer.replace(".json", "");
            var data = isStreakView ? (response["streak"] || []) : (response["series"] || []);
            var state = response["state"] || (data.length ? 'ok' : 'empty');
            setChartHeading(isStreakView, displayName);
            if (!isStreakView && state === 'stale') {
                setChartNote('Keine neuen Daten im Zeitraum' + (response["last_x"] ? ', letzter Stand vom ' + formatDateTime(response["last_x"]) : ', letzter bekannter Stand'));
            } else if (!data.length) {
                setChartNote(isStreakView ? 'Noch keine Streak-Daten' : 'Noch keine Daten');
            } else {
                setChartNote('');
            }
            chart.updateOptions({
                series: [{ name: isStreakView ? 'Watch Streak' : displayName, data: data }],
                noData: { text: NO_DATA_TEXT },
                yaxis: isStreakView
                    ? [{
                        min: 0,
                        forceNiceScale: true,
                        title: { text: 'Watch Streak (Tage)', style: { color: cssVar('--text-muted', '#a3a9c4') } }
                    }]
                    : [{
                        title: { text: (typeof guestView !== 'undefined' && !guestView.points) ? 'Verlauf (relativ)' : 'Kanalpunkte', style: { color: cssVar('--text-muted', '#a3a9c4') } },
                        labels: { show: !(typeof guestView !== 'undefined' && !guestView.points) }
                    }],
                colors: isStreakView ? [cssVar('--accent-orange', '#ff9d45')] : [designDark ? '#00ffaa' : '#006a45']
            });
            clearAnnotations();
            annotations = response["annotations"] || [];
            updateAnnotations();
            setTimeout(function () {
                getStreamerData(streamer);
            }, 300000); // 5 minutes
        }).fail(function (xhr) {
            // Ohne Antwort nicht endlos "Wird geladen" zeigen
            setChartHeading(sortField === 'watch_streak_days', streamer.replace(".json", ""));
            var text = xhr.status === 403 ? 'Bitte anmelden' : 'Daten nicht verfügbar';
            setChartNote(text);
            chart.updateOptions({ series: [], noData: { text: text } });
            setTimeout(function () {
                getStreamerData(streamer);
            }, 60000);
        });
    }
}

function getAllStreamersData() {
    $.getJSON(`./json_all`, function (response) {
        for (var i in response) {
            chart.appendSeries({
                name: response[i]["name"].replace(".json", ""),
                data: response[i]["data"]["series"]
            }, true)
        }
    });
}

function getStreamers() {
    $.getJSON('streamers', {former: $('#show-former').is(':checked') ? 1 : 0}, function (response) {
        streamersList = response;
        sortStreamers();
        renderStreamers();
        if (!streamersList.length && !(typeof guestHideChannels !== 'undefined' && guestHideChannels)) {
            chart.updateOptions({ series: [], noData: { text: 'Noch keine Kanäle mit Daten' } });
        }
    });
}

function renderStreamers() {
    $("#streamers-list").empty();
    var promised = new Promise((resolve, reject) => {
        streamersList.forEach((streamer, index, array) => {
            displayname = streamer.name.replace(".json", "");
            if (sortField == 'points' && streamer['points'] !== undefined) displayname = "<font size='-2' style='color:var(--accent-cyan); font-family:monospace;'>" + streamer['points'] + "</font>&nbsp;" + displayname;
            else if (sortField == 'last_activity') displayname = "<font size='-2' style='color:var(--accent-cyan);'>" + formatDate(streamer['last_activity']) + "</font>&nbsp;" + displayname;
            else if (sortField == 'watch_streak_days' && streamer['watch_streak_days'] !== undefined) displayname = "<font size='-2' style='color:var(--accent-orange); font-family:monospace;'>" + (streamer['watch_streak_days'] ?? '-') + "</font>&nbsp;" + displayname;
            var isActive = currentStreamer === streamer.name;
            if (!isActive && localStorage.getItem("selectedStreamer") === streamer.name) {
                isActive = true;
                currentStreamer = streamer.name;
            }
            var activeClass = isActive ? 'is-active' : '';
            var listItem = `<li id="streamer-${streamer.name.replace(/\./g, '_')}" class="${activeClass}"><a onClick="changeStreamer('${streamer.name}', ${index + 1}); return false;">${displayname}</a></li>`;
            $("#streamers-list").append(listItem);
            if (isActive) {
                // Scroll the selected streamer into view
                var elementId = `streamer-${streamer.name.replace(/\./g, '_')}`;
                var element = document.getElementById(elementId);
                if (element) {
                    element.scrollIntoView({
                        behavior: 'smooth',
                        block: 'center'
                    });
                }
            }
            if (index === array.length - 1) resolve();
        });
    });
    promised.then(() => {
        if ((!currentStreamer || streamersList.findIndex(streamer => streamer.name === currentStreamer) === -1) && streamersList.length > 0) {
            currentStreamer = streamersList[0].name;
        }
        var activeIndex = streamersList.findIndex(streamer => streamer.name === currentStreamer);
        if (activeIndex >= 0) {
            changeStreamer(currentStreamer, activeIndex + 1, true);
        }
    });
}

var SORT_LABELS = {
    'Name ascending': 'Name aufsteigend', 'Name descending': 'Name absteigend',
    'Points ascending': 'Punkte aufsteigend', 'Points descending': 'Punkte absteigend',
    'Last activity ascending': 'Letzte Aktivität aufsteigend', 'Last activity descending': 'Letzte Aktivität absteigend',
    'Streak ascending': 'Streak aufsteigend', 'Streak descending': 'Streak absteigend', 'Sort By': 'Sortieren nach'
};

function normalizeSort(label) {
    return SORT_LABELS[label] || label;
}

function sortFieldFor(label) {
    if (label.includes('Punkte')) return 'points';
    if (label.includes('Letzte Aktivität')) return 'last_activity';
    if (label.includes('Streak')) return 'watch_streak_days';
    return 'name';
}

function sortStreamers() {
    var direction = sortBy.includes('aufsteigend') ? 1 : -1;
    var empty = function (item) { return !item.points && !item.last_activity; };
    streamersList = streamersList.sort((a, b) => {
        // Kanäle ohne Punkte-Verlauf stehen immer unten
        if (empty(a) !== empty(b)) return empty(a) ? 1 : -1;
        return (a[sortField] > b[sortField] ? 1 : -1) * direction;
    });
}

function changeSortBy(option) {
    sortBy = normalizeSort(option.innerText.trim());
    sortField = sortFieldFor(sortBy);
    sortStreamers();
    renderStreamers();
    $('#sorting-by').text(sortBy);
    localStorage.setItem("sort-by", sortBy);
}

function updateAnnotations() {
    if ($('#annotations').prop("checked") === true) {
        clearAnnotations()
        if (annotations && annotations.length > 0)
            annotations.forEach((annotation, index) => {
                annotations[index]['id'] = `id-${index}`
                chart.addXaxisAnnotation(annotation, true)
            })
    } else clearAnnotations()
}

function clearAnnotations() {
    if (annotations && annotations.length > 0)
        annotations.forEach((annotation, index) => {
            chart.removeAnnotation(annotation['id'])
        })
    chart.clearAnnotations();
}

// Toggle bindings
$('#annotations').click(() => {
    updateAnnotations();
});

$('.dropdown').click((e) => {
    e.stopPropagation();
    $('.dropdown').toggleClass('is-active');
});

$(document).click(() => {
    $('.dropdown').removeClass('is-active');
});

// Input date events
$('#startDate').change(() => {
    startDate = new Date($('#startDate').val());
    getStreamerData(currentStreamer);
});
$('#endDate').change(() => {
    endDate = new Date($('#endDate').val());
    getStreamerData(currentStreamer);
});


function esc(value) {
    return String(value === null || value === undefined ? '' : value)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
}

function isTwitchImage(url) {
    if (typeof url !== 'string') return false;
    var parsed;
    try {
        parsed = new URL(url);
    } catch (e) {
        return false;
    }
    if (parsed.protocol !== 'https:') return false;
    return ['jtvnw.net', 'twitchcdn.net', 'twitch.tv', 'ttvnw.net'].some(function (suffix) {
        return parsed.hostname === suffix || parsed.hostname.endsWith('.' + suffix);
    });
}

function imageOrIcon(url, className, iconClass) {
    var holder = el('div', className);
    var icon = el('i', 'fas ' + iconClass);
    holder.appendChild(icon);
    if (isTwitchImage(url)) {
        var img = document.createElement('img');
        img.alt = '';
        img.decoding = 'async';
        img.referrerPolicy = 'no-referrer';
        img.hidden = true;
        img.addEventListener('load', function () {
            if (icon.parentNode) icon.parentNode.removeChild(icon);
            img.hidden = false;
        });
        img.addEventListener('error', function () {
            if (img.parentNode) img.parentNode.removeChild(img);
        });
        img.src = url;
        holder.appendChild(img);
    }
    return holder;
}

function badge(text, kind) {
    return el('span', 'hud-badge ' + (kind || ''), text);
}

function remainingSpan(endUtc) {
    if (!endUtc) return '';
    var end = Date.parse(endUtc);
    if (isNaN(end)) return '';
    var seconds = Math.floor((end - Date.now()) / 1000);
    if (seconds <= 0) return null;
    var days = Math.floor(seconds / 86400);
    var hours = Math.floor((seconds % 86400) / 3600);
    var minutes = Math.floor((seconds % 3600) / 60);
    if (days > 0) return days + ' T. ' + hours + ' Std.';
    if (hours > 0) return hours + ' Std. ' + minutes + ' Min.';
    return minutes + ' Min.';
}

function remainingText(endUtc) {
    var span = remainingSpan(endUtc);
    if (span === null) return 'beendet';
    return span ? 'noch ' + span : '';
}

function progressBar(current, required) {
    var wrap = el('div', 'hud-progress');
    var bar = el('div', 'hud-progress-bar');
    var percent = required > 0 ? Math.min(100, Math.round(current / required * 100)) : 0;
    bar.style.width = percent + '%';
    wrap.appendChild(bar);
    return wrap;
}

var DROPS_PAGE = 25;
var ACTIVE_FILTERS = [
    ['collect', 'Einsammelbar'],
    ['started', 'Angefangen'],
    ['claimed', 'Abgeholt'],
    ['needlink', 'Braucht Spielkonto'],
    ['all', 'Alle']
];
var HISTORY_FILTERS = [
    ['all', 'Alle'],
    ['claimed', 'Abgeholt'],
    ['expired', 'Abgelaufene Drops'],
    ['ended', 'Beendete Kampagnen']
];

function storedValue(key, fallback) {
    try {
        var value = localStorage.getItem(key);
        return value === null ? fallback : value;
    } catch (e) {
        return fallback;
    }
}

function storeValue(key, value) {
    try {
        localStorage.setItem(key, value);
    } catch (e) {
    }
}

var dropsUi = {
    data: null,
    filter: storedValue('dropsFilter2', 'collect'),
    search: '',
    activeLimit: DROPS_PAGE,
    open: {},
    touched: {},
    historyOpen: storedValue('dropsHistoryOpen', '0') === '1',
    historyFilter: storedValue('dropsHistoryFilter', 'all'),
    historySearch: '',
    historyLimit: DROPS_PAGE
};

function campaignKey(campaign) {
    return campaign.id || (campaign.spiel + '|' + campaign.kampagne);
}

function campaignRestMinutes(campaign) {
    var progress = campaignProgress(campaign);
    if (campaign.tages_drop || progress.done <= 0 || (progress.total > 0 && progress.claimed === progress.total)) return null;
    var rest = 0;
    (campaign.drops || []).forEach(function (drop) {
        if (drop.abgeholt) return;
        rest += Math.max(0, (drop.minuten_noetig || 0) - (drop.minuten_aktuell || 0));
    });
    return rest;
}

function campaignStarted(campaign) {
    return campaignRestMinutes(campaign) !== null;
}

function campaignFilterGroup(campaign) {
    if (campaign.konto_verbunden === 'nein') return 'needlink';
    if (campaign.status === 'nichts per Zuschauen machbar' || campaign.status === 'nur mit Abo') return 'other';
    var progress = campaignProgress(campaign);
    if (campaign.tages_drop || (progress.total > 0 && progress.claimed === progress.total)) return 'claimed';
    return 'collect';
}

function campaignGroup(campaign) {
    if (campaign.status === 'Creator-Quest ausgeschaltet') return 'creatoroff';
    if (String(campaign.status || '').indexOf('läuft') === 0) return 'running';
    if (campaign.konto_verbunden === 'nein' || campaign.pausiert || campaign.status === 'nur mit Abo' || campaign.status === 'nichts per Zuschauen machbar') return 'action';
    if (campaign.tages_drop) return 'daily';
    if (campaign.status === 'gerade kein Live-Kanal') return 'waiting';
    return 'waiting';
}

function isCurrentCampaign(campaign, current) {
    return !!(current && current.kampagne && current.kampagne === campaign.kampagne && (!current.spiel || current.spiel === campaign.spiel));
}

function campaignProgress(campaign) {
    var drops = campaign.drops || [];
    var needed = 0;
    var done = 0;
    var claimed = 0;
    drops.forEach(function (drop) {
        var required = drop.minuten_noetig || 0;
        needed += required;
        done += drop.abgeholt ? required : Math.min(drop.minuten_aktuell || 0, required);
        if (drop.abgeholt) claimed += 1;
    });
    return {total: drops.length, claimed: claimed, needed: needed, done: done};
}

function filterChips(filters, counts, selected, onPick) {
    var wrap = el('div', 'drops-chips');
    filters.forEach(function (entry) {
        var chip = el('button', 'drops-chip' + (entry[0] === selected ? ' is-active' : ''));
        chip.type = 'button';
        chip.appendChild(el('span', '', entry[1]));
        chip.appendChild(el('span', 'drops-chip-count', String(counts[entry[0]] || 0)));
        chip.addEventListener('click', function () { onPick(entry[0]); });
        wrap.appendChild(chip);
    });
    return wrap;
}

function searchField(placeholder, value, onInput) {
    var input = el('input', 'input drops-search');
    input.type = 'search';
    input.placeholder = placeholder;
    input.value = value;
    input.setAttribute('aria-label', placeholder);
    input.addEventListener('input', function () { onInput(input.value); });
    return input;
}

function matchesSearch(text, query) {
    if (!query) return true;
    return text.toLowerCase().indexOf(query.toLowerCase()) !== -1;
}

function buildDropsSkeleton(root) {
    root.textContent = '';
    var updated = el('p', 'drops-updated');
    updated.id = 'drops-updated';
    root.appendChild(updated);
    var linkChecked = el('p', 'drops-updated');
    linkChecked.id = 'drops-links-checked';
    root.appendChild(linkChecked);

    var active = el('div', 'box drops-block');
    var activeHead = el('div', 'drops-block-head');
    var activeTitle = el('div', 'drops-block-title', 'Aktive Kampagnen');
    activeTitle.appendChild(el('span', 'drops-block-count'));
    activeTitle.lastChild.id = 'drops-active-count';
    activeHead.appendChild(activeTitle);
    active.appendChild(activeHead);
    var activeTools = el('div', 'drops-toolbar');
    var activeChips = el('div', 'drops-chips-wrap');
    activeChips.id = 'drops-active-chips';
    activeTools.appendChild(activeChips);
    activeTools.appendChild(searchField('Spiel oder Kampagne suchen', dropsUi.search, function (value) {
        dropsUi.search = value;
        dropsUi.activeLimit = DROPS_PAGE;
        fillActiveCampaigns();
    }));
    active.appendChild(activeTools);
    var activeList = el('div', 'drops-list');
    activeList.id = 'drops-active-list';
    active.appendChild(activeList);
    root.appendChild(active);

    var history = el('div', 'box drops-block');
    history.id = 'drops-history';
    var toggle = el('button', 'drops-block-head is-toggle');
    toggle.type = 'button';
    toggle.id = 'drops-history-toggle';
    var historyTitle = el('div', 'drops-block-title', 'Verlauf');
    historyTitle.appendChild(el('span', 'drops-block-count'));
    historyTitle.lastChild.id = 'drops-history-count';
    toggle.appendChild(historyTitle);
    toggle.appendChild(el('i', 'fas fa-chevron-down drops-chevron'));
    toggle.addEventListener('click', function () {
        dropsUi.historyOpen = !dropsUi.historyOpen;
        storeValue('dropsHistoryOpen', dropsUi.historyOpen ? '1' : '0');
        fillHistory();
    });
    history.appendChild(toggle);
    var body = el('div', 'drops-history-body');
    body.id = 'drops-history-body';
    var historyTools = el('div', 'drops-toolbar');
    var historyChips = el('div', 'drops-chips-wrap');
    historyChips.id = 'drops-history-chips';
    historyTools.appendChild(historyChips);
    historyTools.appendChild(searchField('Belohnung, Spiel oder Kampagne suchen', dropsUi.historySearch, function (value) {
        dropsUi.historySearch = value;
        dropsUi.historyLimit = DROPS_PAGE;
        fillHistory();
    }));
    body.appendChild(historyTools);
    var table = el('div', 'drops-table');
    table.id = 'drops-history-table';
    body.appendChild(table);
    history.appendChild(body);
    root.appendChild(history);
    root.dataset.ready = '1';
}

function renderDrops(data) {
    var root = document.getElementById('drops-content');
    dropsUi.data = data || {};
    if (root.dataset.ready !== '1') buildDropsSkeleton(root);
    document.getElementById('drops-updated').textContent = dropsUi.data.aktualisiert ? 'Aktualisiert ' + dropsUi.data.aktualisiert : '';
    document.getElementById('drops-links-checked').textContent = dropsUi.data.konten_geprueft ? 'Spielkonten zuletzt geprüft: ' + dropsUi.data.konten_geprueft : 'Spielkonten noch nicht geprüft';
    fillActiveCampaigns();
    fillHistory();
}

function fillActiveCampaigns() {
    var data = dropsUi.data || {};
    var current = data.jetzt;
    var campaigns = (data.kampagnen || []).slice();
    var rank = {running: 1, waiting: 2, daily: 3, action: 4, creatoroff: 6};
    campaigns.sort(function (a, b) {
        var ra = isCurrentCampaign(a, current) ? 0 : (a.aktiv ? rank[campaignGroup(a)] : 5);
        var rb = isCurrentCampaign(b, current) ? 0 : (b.aktiv ? rank[campaignGroup(b)] : 5);
        if (ra !== rb) return ra - rb;
        return (Date.parse(a.ende_utc) || 8.64e15) - (Date.parse(b.ende_utc) || 8.64e15);
    });
    var counts = {all: campaigns.length, collect: 0, started: 0, claimed: 0, needlink: 0, other: 0};
    campaigns.forEach(function (campaign) {
        counts[campaignFilterGroup(campaign)] += 1;
        if (campaignStarted(campaign)) counts.started += 1;
    });
    var chips = document.getElementById('drops-active-chips');
    chips.textContent = '';
    chips.appendChild(filterChips(ACTIVE_FILTERS, counts, dropsUi.filter, function (value) {
        dropsUi.filter = value;
        dropsUi.activeLimit = DROPS_PAGE;
        storeValue('dropsFilter2', value);
        fillActiveCampaigns();
    }));
    document.getElementById('drops-active-count').textContent = campaigns.length;
    var list = document.getElementById('drops-active-list');
    list.textContent = '';
    if ((data.hinweise || []).length) {
        var warnBox = el('div', 'drops-selfcheck');
        warnBox.appendChild(el('div', 'drops-selfcheck-title', 'Selbstprüfung'));
        data.hinweise.forEach(function (text) { warnBox.appendChild(el('div', 'drops-selfcheck-line', text)); });
        list.appendChild(warnBox);
    }
    var shown = campaigns.filter(function (campaign) {
        if (dropsUi.filter === 'started') {
            if (!campaignStarted(campaign)) return false;
        } else if (dropsUi.filter !== 'all' && campaignFilterGroup(campaign) !== dropsUi.filter) return false;
        return matchesSearch(campaign.spiel + ' ' + campaign.kampagne, dropsUi.search);
    });
    if (campaigns.length === 0) {
        list.appendChild(el('div', 'drops-empty', 'Zurzeit keine aktiven Drop-Kampagnen. Die Liste füllt sich, sobald der Miner deine Kampagnen geprüft hat.'));
        return;
    }
    if (shown.length === 0) {
        list.appendChild(el('div', 'drops-empty', 'Keine Kampagne passt zu diesem Filter.'));
        return;
    }
    var games = groupByGame(shown);
    games.slice(0, dropsUi.activeLimit).forEach(function (game) {
        if (game.campaigns.length === 1) {
            list.appendChild(campaignRow(game.campaigns[0], isCurrentCampaign(game.campaigns[0], current)));
        } else {
            list.appendChild(gameRow(game, current));
        }
    });
    if (games.length > dropsUi.activeLimit) {
        var more = el('button', 'button drops-more', 'Mehr anzeigen (' + (games.length - dropsUi.activeLimit) + ' weitere)');
        more.type = 'button';
        more.addEventListener('click', function () {
            dropsUi.activeLimit += DROPS_PAGE;
            fillActiveCampaigns();
        });
        list.appendChild(more);
    }
}

function groupByGame(campaigns) {
    var games = [];
    var byKey = {};
    campaigns.forEach(function (campaign) {
        var key = (campaign.spiel || 'Unbekanntes Spiel').toLowerCase();
        if (!byKey[key]) {
            byKey[key] = {key: key, name: campaign.spiel || 'Unbekanntes Spiel', image: campaign.spiel_bild, campaigns: []};
            games.push(byKey[key]);
        }
        if (!byKey[key].image && campaign.spiel_bild) byKey[key].image = campaign.spiel_bild;
        byKey[key].campaigns.push(campaign);
    });
    return games;
}

function gameRow(game, current) {
    var key = 'game:' + game.key;
    var hasCurrent = game.campaigns.some(function (campaign) { return isCurrentCampaign(campaign, current); });
    var open = dropsUi.touched[key] ? !!dropsUi.open[key] : hasCurrent;
    var lead = game.campaigns[0];
    var group = campaignGroup(lead);
    var counts = {running: 0, waiting: 0, action: 0, daily: 0, creatoroff: 0};
    var claimed = 0;
    var total = 0;
    var done = 0;
    var needed = 0;
    var soonest = null;
    game.campaigns.forEach(function (campaign) {
        counts[campaignGroup(campaign)] += 1;
        var progress = campaignProgress(campaign);
        claimed += progress.claimed;
        total += progress.total;
        done += progress.done;
        needed += progress.needed;
        var end = Date.parse(campaign.ende_utc);
        if (!isNaN(end) && end > Date.now() && (soonest === null || end < soonest)) soonest = end;
    });
    var row = el('div', 'drops-row is-game is-' + group + (hasCurrent ? ' is-current' : '') + (open ? ' is-open' : ''));
    var head = el('button', 'drops-row-head');
    head.type = 'button';
    head.setAttribute('aria-expanded', open ? 'true' : 'false');
    head.appendChild(imageOrIcon(game.image, 'drops-row-image', 'fa-gamepad'));
    var main = el('div', 'drops-row-main');
    var line = el('div', 'drops-row-line');
    line.appendChild(el('span', 'drops-row-game', game.name));
    line.appendChild(badge(game.campaigns.length + ' Kampagnen', 'is-cyan'));
    if (hasCurrent) line.appendChild(badge('Schaut', ''));
    main.appendChild(line);
    var parts = [];
    if (counts.running) parts.push(counts.running + ' laufen');
    if (counts.waiting) parts.push(counts.waiting + ' warten auf Live');
    if (counts.action) parts.push(counts.action + ' brauchen Handlung');
    if (counts.daily) parts.push(counts.daily + ' heute erledigt');
    main.appendChild(el('div', 'drops-row-campaign', parts.join(' · ')));
    main.appendChild(progressBar(done, needed));
    head.appendChild(main);
    var side = el('div', 'drops-row-side');
    side.appendChild(el('span', 'drops-status is-' + group, lead.status));
    var facts = [];
    if (total) facts.push(claimed + '/' + total + ' Drops');
    if (soonest !== null) {
        var firstSpan = remainingSpan(new Date(soonest).toISOString());
        if (firstSpan) facts.push('erste endet in ' + firstSpan);
    }
    side.appendChild(el('span', 'drops-row-facts', facts.join(' · ')));
    head.appendChild(side);
    head.appendChild(el('i', 'fas fa-chevron-down drops-chevron'));
    head.addEventListener('click', function () {
        dropsUi.touched[key] = true;
        dropsUi.open[key] = !open;
        fillActiveCampaigns();
    });
    row.appendChild(head);
    if (open) {
        var inner = el('div', 'drops-game-campaigns');
        game.campaigns.forEach(function (campaign) {
            inner.appendChild(campaignRow(campaign, isCurrentCampaign(campaign, current)));
        });
        row.appendChild(inner);
    }
    return row;
}

function campaignRow(campaign, isCurrent) {
    var key = campaignKey(campaign);
    var open = dropsUi.touched[key] ? !!dropsUi.open[key] : isCurrent;
    var group = campaignGroup(campaign);
    var row = el('div', 'drops-row is-' + group + (isCurrent ? ' is-current' : '') + (campaign.aktiv ? '' : ' is-off') + (open ? ' is-open' : ''));
    var head = el('button', 'drops-row-head');
    head.type = 'button';
    head.setAttribute('aria-expanded', open ? 'true' : 'false');
    head.appendChild(imageOrIcon(campaign.spiel_bild, 'drops-row-image', 'fa-gamepad'));
    var main = el('div', 'drops-row-main');
    var line = el('div', 'drops-row-line');
    line.appendChild(el('span', 'drops-row-game', campaign.spiel || 'Unbekanntes Spiel'));
    if (isCurrent) {
        var nowData = (dropsUi.data || {}).jetzt || {};
        line.appendChild(badge(nowData.kanal ? 'Sammelt gerade bei ' + nowData.kanal : 'Sammelt gerade', 'is-now'));
    }
    if (campaign.art === 'Quest') line.appendChild(badge('Quest', 'is-cyan'));
    if (campaign.abo_hinweis) line.appendChild(badge(campaign.abo_hinweis, 'is-warn'));
    else if (campaign.abo_noetig) line.appendChild(badge('Sub nötig', 'is-warn'));
    if (campaign.konto_verbunden === 'nein') line.appendChild(badge('Konto verknüpfen', 'is-warn'));
    var restMinutes = campaignRestMinutes(campaign);
    if (restMinutes !== null) line.appendChild(badge('Angefangen: noch ' + restMinutes + ' Min.' + (campaign.endet ? ', endet ' + campaign.endet : ''), 'is-now'));
    if (campaign.tages_drop) line.appendChild(badge('Täglich', 'is-cyan'));
    else if (campaign.taeglich) line.appendChild(badge('Täglicher Drop', 'is-cyan'));
    if (campaign.creator_quest) line.appendChild(badge('Creator-Quest', 'is-cyan'));
    if (campaign.vorrang && campaign.aktiv) line.appendChild(badge('VORRANG', 'is-now'));
    if (!campaign.aktiv) line.appendChild(badge('Aus', 'is-muted'));
    main.appendChild(line);
    main.appendChild(el('div', 'drops-row-campaign', campaign.kampagne));
    var progress = campaignProgress(campaign);
    main.appendChild(progressBar(progress.done, progress.needed));
    head.appendChild(main);
    var side = el('div', 'drops-row-side');
    side.appendChild(el('span', 'drops-status is-' + group, campaign.status));
    var facts = [];
    if (progress.total) facts.push(progress.claimed + '/' + progress.total + ' Drops');
    var left = remainingText(campaign.ende_utc);
    if (left) facts.push(left);
    if (campaign.naechster_start) facts.push('nächster Start ' + campaign.naechster_start);
    side.appendChild(el('span', 'drops-row-facts', facts.join(' · ')));
    head.appendChild(side);
    head.appendChild(el('i', 'fas fa-chevron-down drops-chevron'));
    head.addEventListener('click', function () {
        dropsUi.touched[key] = true;
        dropsUi.open[key] = !open;
        fillActiveCampaigns();
    });
    row.appendChild(head);
    if (open) row.appendChild(campaignDetails(campaign));
    return row;
}

function campaignDetails(campaign) {
    var details = el('div', 'drops-row-details');
    if (campaign.endet) details.appendChild(el('div', 'drop-end', 'Endet ' + campaign.endet + (campaign.offen ? ' · ' + campaign.offen : '')));
    if (campaign.naechster_drop) details.appendChild(el('div', 'drop-end', 'Nächster Drop: ' + campaign.naechster_drop));
    if (campaign.konto_verbunden === 'nein' && campaign.konto_link && /^https?:\/\//i.test(campaign.konto_link)) {
        var link = el('a', 'button', 'Spielkonto verknüpfen');
        link.href = campaign.konto_link;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        details.appendChild(link);
    }
    if (campaign.kanaele && campaign.kanaele.indexOf('nur ') === 0) details.appendChild(el('div', 'drop-end', 'Kanal: ' + campaign.kanaele.slice(4)));
    var list = el('div', 'drop-items');
    (campaign.drops || []).forEach(function (drop) {
        var item = el('div', 'drop-item' + (drop.abgeholt ? ' is-done' : ''));
        item.appendChild(imageOrIcon(drop.bild, 'drop-item-image', 'fa-gift'));
        var body = el('div', 'drop-item-body');
        body.appendChild(el('div', 'drop-item-name', drop.belohnung || drop.name || 'Drop'));
        var meta = el('div', 'drop-item-meta');
        if (drop.abgeholt) {
            meta.appendChild(badge('Abgeholt', ''));
        } else {
            meta.appendChild(el('span', '', drop.minuten_aktuell + ' of ' + drop.minuten_noetig + ' min'));
            if (drop.tage) meta.appendChild(badge(drop.tage, 'is-cyan'));
            if (drop.abo_noetig) meta.appendChild(badge(drop.abos && drop.abos > 1 ? drop.abos + ' Subs nötig, auch verschenkt' : 'Sub nötig', 'is-warn'));
        }
        body.appendChild(meta);
        body.appendChild(progressBar(drop.abgeholt ? 1 : drop.minuten_aktuell, drop.abgeholt ? 1 : drop.minuten_noetig));
        item.appendChild(body);
        list.appendChild(item);
    });
    if (!(campaign.drops || []).length) list.appendChild(el('div', 'drops-empty', 'Noch keine Drop-Details bekannt.'));
    details.appendChild(list);
    return details;
}

function historyTime(text, fallback) {
    var parsed = text ? Date.parse(String(text).replace(' ', 'T')) : NaN;
    return isNaN(parsed) ? (fallback || 0) : parsed;
}

function historyRows(history) {
    var rows = [];
    (history.abgeholt || []).forEach(function (item) {
        rows.push({kind: 'claimed', image: item.item_art_url, title: item.benefit || item.item_name || 'Drop', game: item.category, campaign: item.campaign, date: item.datetime, time: historyTime(item.datetime, item.x)});
    });
    (history.abgelaufen || []).forEach(function (item) {
        rows.push({kind: 'expired', image: item.item_art_url, title: item.benefit || item.item_name || 'Drop', game: item.category, campaign: item.campaign, date: item.datetime, time: historyTime(item.datetime, item.x)});
    });
    (history.kampagnen || []).forEach(function (item) {
        var detail = item.drops_gesamt ? item.drops_abgeholt + ' von ' + item.drops_gesamt + ' Drops abgeholt' : '';
        rows.push({kind: 'ended', completed: item.abgeschlossen, image: item.spiel_bild, title: item.kampagne, game: item.spiel, campaign: detail, date: item.endet, time: Date.parse(item.ende_utc) || 0});
    });
    rows.sort(function (a, b) { return b.time - a.time; });
    return rows;
}

var HISTORY_LABELS = {claimed: ['Abgeholt', ''], expired: ['Abgelaufen', 'is-warn'], ended: ['Beendet', 'is-muted']};

function fillHistory() {
    var box = document.getElementById('drops-history');
    var rows = historyRows((dropsUi.data || {}).verlauf || {});
    var counts = {all: rows.length, claimed: 0, expired: 0, ended: 0};
    rows.forEach(function (row) { counts[row.kind] += 1; });
    document.getElementById('drops-history-count').textContent = rows.length;
    box.classList.toggle('is-open', dropsUi.historyOpen);
    document.getElementById('drops-history-toggle').setAttribute('aria-expanded', dropsUi.historyOpen ? 'true' : 'false');
    if (!dropsUi.historyOpen) return;
    var chips = document.getElementById('drops-history-chips');
    chips.textContent = '';
    chips.appendChild(filterChips(HISTORY_FILTERS, counts, dropsUi.historyFilter, function (value) {
        dropsUi.historyFilter = value;
        dropsUi.historyLimit = DROPS_PAGE;
        storeValue('dropsHistoryFilter', value);
        fillHistory();
    }));
    var shown = rows.filter(function (row) {
        if (dropsUi.historyFilter !== 'all' && row.kind !== dropsUi.historyFilter) return false;
        return matchesSearch([row.title, row.game, row.campaign].join(' '), dropsUi.historySearch);
    });
    var table = document.getElementById('drops-history-table');
    table.textContent = '';
    if (shown.length === 0) {
        table.appendChild(el('div', 'drops-empty', rows.length ? 'Nichts passt zu diesem Filter.' : 'Hier ist noch nichts.'));
        return;
    }
    var header = el('div', 'drops-table-row is-header');
    ['', 'Belohnung / Kampagne', 'Spiel', 'Kampagne / Ergebnis', 'Art', 'Datum'].forEach(function (text) {
        header.appendChild(el('div', 'drops-cell', text));
    });
    table.appendChild(header);
    shown.slice(0, dropsUi.historyLimit).forEach(function (row) {
        var line = el('div', 'drops-table-row is-' + row.kind);
        var icon = el('div', 'drops-cell is-icon');
        icon.appendChild(imageOrIcon(row.image, 'drop-item-image is-small', row.kind === 'ended' ? 'fa-gamepad' : 'fa-gift'));
        line.appendChild(icon);
        line.appendChild(el('div', 'drops-cell is-title', row.title));
        line.appendChild(el('div', 'drops-cell is-game', row.game || ''));
        line.appendChild(el('div', 'drops-cell is-campaign', row.campaign || ''));
        var type = el('div', 'drops-cell is-type');
        var label = HISTORY_LABELS[row.kind];
        type.appendChild(badge(row.kind === 'ended' && row.completed ? 'Abgeschlossen' : label[0], row.kind === 'ended' && row.completed ? 'is-cyan' : label[1]));
        line.appendChild(type);
        line.appendChild(el('div', 'drops-cell is-date', row.date || ''));
        table.appendChild(line);
    });
    if (shown.length > dropsUi.historyLimit) {
        var more = el('button', 'button drops-more', 'Mehr anzeigen (' + (shown.length - dropsUi.historyLimit) + ' weitere)');
        more.type = 'button';
        more.addEventListener('click', function () {
            dropsUi.historyLimit += DROPS_PAGE;
            fillHistory();
        });
        table.appendChild(more);
    }
}

function loadDrops() {
    $.getJSON('/drops', renderDrops);
}

function renderWatching(data) {
    var root = document.getElementById('watching-list');
    root.textContent = '';
    var channels = data.channels || [];
    if (channels.length === 0) {
        root.appendChild(el('span', 'watching-empty', 'Zurzeit wird nichts geschaut.'));
    }
    channels.forEach(function (channel) {
        var chip = el('div', 'watching-chip');
        chip.appendChild(el('span', 'watching-name', channel.username));
        (channel.reasons || []).forEach(function (reason) {
            chip.appendChild(badge(reason, reason === 'Drop' ? '' : (reason === 'Streak' ? 'is-warn' : 'is-cyan')));
        });
        if (channel.game) chip.appendChild(el('span', 'watching-game', channel.game));
        if (channel.streak_days !== null && channel.streak_days !== undefined) {
            chip.appendChild(el('span', 'watching-streak', channel.streak_days + 'd'));
        }
        root.appendChild(chip);
    });
    var loan = data.streak_loan || {};
    var note = document.getElementById('watching-note');
    if (loan.active && loan.login) {
        note.textContent = 'Der Drop-Platz ist kurz verliehen an ' + loan.login + ' für einen Streak.';
        note.style.display = 'block';
    } else {
        note.style.display = 'none';
    }
}

function loadWatching() {
    $.getJSON('/watching', renderWatching).always(function () {
        setTimeout(loadWatching, logPollInterval);
    });
}

var overviewPeriod = 'day';
try { if (localStorage.getItem('overviewPeriod') === 'week') overviewPeriod = 'week'; } catch (error) { }

function overviewNumber(value) {
    return Number(value || 0).toLocaleString('de-DE');
}

function overviewDate(day) {
    var parts = String(day || '').split('-');
    return parts.length === 3 ? parts[2] + '.' + parts[1] + '.' + parts[0] : String(day || '');
}

function overviewBlock(entry, labels, week) {
    var box = el('section', 'box overview-card');
    var head = el('div', 'overview-card-head');
    head.appendChild(el('div', 'overview-card-title', entry.label || ''));
    var range = entry.last_day && entry.last_day !== entry.day ? overviewDate(entry.day) + ' bis ' + overviewDate(entry.last_day) : overviewDate(entry.day);
    head.appendChild(el('div', 'overview-card-range', range));
    box.appendChild(head);

    var total = el('div', 'overview-total-row');
    total.appendChild(el('span', 'overview-total', overviewNumber(entry.total)));
    total.appendChild(el('span', 'overview-total-unit', 'Punkte'));
    var compare = entry.vergleich || {};
    if (compare.percent !== null && compare.percent !== undefined) {
        var up = compare.percent >= 0;
        total.appendChild(el('span', 'overview-delta ' + (up ? 'is-up' : 'is-down'), (up ? '\u25B2 +' : '\u25BC ') + compare.percent + ' %'));
    }
    box.appendChild(total);
    if (compare.average !== null && compare.average !== undefined) {
        var base = entry.partial ? 'Gleiche Zeitspanne, Schnitt der letzten 4 ' : 'Schnitt der letzten 4 ';
        box.appendChild(el('div', 'overview-compare', base + (week ? 'Wochen: ' : 'gleichen Wochentage: ') + overviewNumber(compare.average)));
    }

    var kinds = ['watch', 'claim', 'streak', 'raid', 'other'].filter(function (kind) { return entry[kind]; });
    if (kinds.length) {
        var list = el('div', 'overview-kinds');
        kinds.forEach(function (kind) {
            var share = entry.total > 0 ? Math.round(entry[kind] / entry.total * 100) : 0;
            var row = el('div', 'overview-kind');
            row.appendChild(el('span', 'overview-kind-name', labels[kind] || kind));
            row.appendChild(el('span', 'overview-kind-value', overviewNumber(entry[kind])));
            var bar = el('div', 'overview-kind-bar');
            var fill = el('div', 'overview-kind-fill');
            fill.style.width = share + '%';
            bar.appendChild(fill);
            row.appendChild(bar);
            list.appendChild(row);
        });
        box.appendChild(list);
    }

    var tiles = el('div', 'overview-tiles');
    [
        ['Streak-Gutschriften', entry.streak_count || 0],
        ['Serien geschützt', entry.event_rescued || 0],
        ['Serien abgebrochen', entry.event_broken || 0],
        ['Serien verloren', entry.event_lost || 0],
        ['Drops gutgeschrieben', entry.drops || 0]
    ].forEach(function (item) {
        var tile = el('div', 'overview-tile');
        tile.appendChild(el('div', 'overview-tile-value', overviewNumber(item[1])));
        tile.appendChild(el('div', 'overview-tile-label', item[0]));
        tiles.appendChild(tile);
    });
    box.appendChild(tiles);
    var badges = entry.badges || [];
    box.appendChild(el('div', 'overview-badges', 'Neue Abzeichen: ' + (badges.length ? badges.join(', ') : 'keine')));
    return box;
}

var overviewChart = null;

function overviewSigned(value) {
    return (value > 0 ? '+' : '') + overviewNumber(value);
}

// Bars: points per hour (day) or per weekday (week); line: average of the
// last 4 equal weekdays / weeks over the same span. Tooltip with the difference.
function overviewCourse(course, labels, week) {
    var box = el('section', 'box overview-card is-wide');
    var head = el('div', 'overview-card-head');
    head.appendChild(el('div', 'overview-card-title', week ? 'Verlauf der Woche' : 'Verlauf des Tages'));
    head.appendChild(el('div', 'overview-card-range', week ? 'je Wochentag gegen den Schnitt der letzten 4 Wochen' : 'je Stunde gegen den Schnitt der letzten 4 gleichen Wochentage'));
    box.appendChild(head);
    var holder = el('div', 'overview-course');
    box.appendChild(holder);
    var buckets = course.buckets;
    var dark = (typeof designDark !== 'undefined') ? designDark : true;
    setTimeout(function () {
        if (overviewChart) { try { overviewChart.destroy(); } catch (error) { } }
        if (typeof ApexCharts === 'undefined') { return; }
        overviewChart = new ApexCharts(holder, {
            chart: { height: 280, type: 'line', toolbar: { show: false }, background: 'transparent', foreColor: cssVar('--text-muted', dark ? '#a3a9c4' : '#4b5168') },
            theme: { mode: dark ? 'dark' : 'light' },
            series: [
                { name: 'Heute', type: 'column', data: buckets.map(function (b) { return b.total; }) },
                { name: 'Schnitt', type: 'line', data: buckets.map(function (b) { return b.average === null ? null : b.average; }) }
            ],
            colors: [dark ? '#00ffaa' : '#006a45', cssVar('--accent-orange', dark ? '#ff9d45' : '#9a4a00')],
            stroke: { width: [0, 3], curve: 'smooth' },
            xaxis: { categories: buckets.map(function (b) { return week ? b.label : b.label; }), title: { text: week ? '' : 'Uhr' } },
            yaxis: { labels: { formatter: function (value) { return overviewNumber(Math.round(value)); } } },
            dataLabels: { enabled: false },
            grid: { borderColor: dark ? '#222538' : '#d3d8e4' },
            legend: { position: 'top' },
            tooltip: {
                shared: true,
                custom: function (options) {
                    var b = buckets[options.dataPointIndex];
                    var title = week ? b.label + ' ' + b.von.slice(0, 6) : (b.label + ' bis ' + b.bis + ' Uhr');
                    var text = '<div class="overview-tooltip"><b>' + title + '</b><br>' + overviewNumber(b.total) + ' Punkte';
                    if (b.average !== null && b.average !== undefined) {
                        text += ', Schnitt ' + (week ? 'Wochen ' : 'gleiche Wochentage ') + overviewNumber(b.average) + ', ' + overviewSigned(b.diff);
                        if (b.percent !== null && b.percent !== undefined) { text += ' (' + (b.percent > 0 ? '+' : '') + b.percent + ' %)'; }
                    }
                    var parts = ['watch', 'claim', 'streak', 'raid', 'other'].filter(function (kind) { return b[kind] || (b.average_kinds && b.average_kinds[kind]); }).map(function (kind) {
                        var avg = b.average_kinds ? b.average_kinds[kind] : 0;
                        return (labels[kind] || kind) + ' ' + overviewNumber(b[kind]) + ' (Schnitt ' + overviewNumber(avg) + ')';
                    });
                    if (parts.length) { text += '<br>' + parts.join('<br>'); }
                    if (b.partial) { text += '<br><i>läuft noch, gleiche Zeitspanne verglichen</i>'; }
                    return text + '</div>';
                }
            }
        });
        overviewChart.render();
    }, 0);
    return box;
}

function renderOverview(data) {
    var root = document.getElementById('overview-content');
    if (!root || !data || !data.aktuell) return;
    root.textContent = '';
    var labels = data.labels || {};
    var week = data.period === 'week';
    root.appendChild(overviewBlock(data.aktuell, labels, week));
    root.appendChild(overviewBlock(data.vorher, labels, week));
    if (data.verlauf && data.verlauf.buckets && data.verlauf.buckets.length) {
        root.appendChild(overviewCourse(data.verlauf, labels, week));
    }
    var streaks = data.streaks_aktuell || {};
    var names = Object.keys(streaks);
    if (names.length) {
        var box = el('section', 'box overview-card is-wide');
        box.appendChild(el('div', 'overview-card-title', 'Aktuelle Watch-Streaks'));
        box.appendChild(el('div', 'overview-badges', names.map(function (name) { return name + ' ' + streaks[name]; }).join(', ')));
        root.appendChild(box);
    }
}

function loadOverview() {
    // The page exists only for the signed in owner; the data come from an
    // authenticated route that answers guests with 403.
    if (!document.getElementById('overview-panel')) return;
    $.getJSON('/daily_summary', { period: overviewPeriod }, renderOverview);
}

function setOverviewPeriod(period) {
    overviewPeriod = period;
    try { localStorage.setItem('overviewPeriod', period); } catch (error) { }
    $('#overview-day').toggleClass('is-active', period === 'day');
    $('#overview-week').toggleClass('is-active', period === 'week');
    loadOverview();
}

function showView(name, fromAnchor) {
    if (!fromAnchor) setAnchor(name === 'charts' ? '' : (name === 'overview' ? 'uebersicht' : name));
    $('body').toggleClass('view-drops', name === 'drops');
    $('body').toggleClass('view-overview', name === 'overview');
    $('.view-switch .button').removeClass('is-active');
    $('#switch-' + name).addClass('is-active');
    localStorage.setItem('dashboardTab', name);
    rememberArea(name === 'charts' ? 'chart' : name);
    if (name === 'drops') loadDrops();
    if (name === 'overview') loadOverview();
}

function checkUpdate() {
    $.getJSON('/update_info', function (info) {
        if (!info.available || !info.latest) return;
        if (localStorage.getItem('updateDismissed') === info.latest) return;
        $('#update-text').text('Version ' + info.latest + ' ist verfügbar. Zum Installieren den Miner neu starten.');
        $('#update-banner').show().data('version', info.latest);
    });
}

// Bereich aus dem Anker herstellen. Was es fuer den Besucher nicht gibt (Gast ohne
// Uebersicht, Logs aus), faellt auf die Hauptansicht zurueck.
function applyAnchor(initial) {
    var anchor = currentAnchor();
    var stored = '';
    try { stored = initial ? (localStorage.getItem('dashboardArea') || '') : ''; } catch (error) { }
    var mobile = isMobileLayout();
    var area = pickArea(anchor, stored, function (name) {
        if (mobile) return !!document.getElementById('btn-tab-' + name);
        if (name === 'streamers') return false;
        if (name === 'logs') return !!$('#log-panel').length;
        return !!$('#switch-' + name).length;
    });
    if (mobile) {
        var button = document.getElementById('btn-tab-' + area) || document.getElementById('btn-tab-chart');
        if (area !== 'chart' || !initial) switchMobileTab(area, button, true);
        return;
    }
    var view = area === 'drops' || area === 'overview' ? area : 'charts';
    showView(view, true);
    if (area === 'logs') {
        // Am PC stehen die Logs unter der Ansicht: einschalten und hinscrollen.
        if (!$('#log').prop('checked')) $('#log').prop('checked', true).trigger('change');
        document.getElementById('log-panel').scrollIntoView();
    }
}

$(document).ready(function () {
    $('#switch-charts').click(function () { showView('charts'); });
    $('#switch-drops').click(function () { showView('drops'); });
    $('#switch-overview').click(function () { showView('overview'); });
    $('#overview-day').click(function () { setOverviewPeriod('day'); });
    $('#overview-week').click(function () { setOverviewPeriod('week'); });
    $('#log-pause').click(toggleLogPause);
    $('#update-dismiss').click(function () {
        localStorage.setItem('updateDismissed', String($('#update-banner').data('version')));
        $('#update-banner').hide();
    });
    applyAnchor(true);
    $(window).on('popstate', function () { applyAnchor(false); });
    loadWatching();
    checkUpdate();
    setInterval(function () {
        if ($('body').hasClass('view-drops') || $('#drops-panel').hasClass('mobile-show')) loadDrops();
        if ($('body').hasClass('view-overview') || $('#overview-panel').hasClass('mobile-show')) loadOverview();
    }, 60000);
});

$(document).on('change', '#show-former', function () { getStreamers(); });
(function pollImport() {
    $.getJSON('import_status', function (s) {
        var box = $('#import-banner');
        if (s.notice) { box.text(s.notice).show(); }
        if (s.running) {
            box.text('Statistik-Import läuft (' + s.done + ' von ' + s.total + ')').show();
            setTimeout(pollImport, 5000);
        } else {
            if (box.is(':visible') && !s.notice) { box.hide(); getStreamers(); }
            setTimeout(pollImport, 60000);
        }
    }).fail(function () { setTimeout(pollImport, 60000); });
})();

(function logCollapse() {
    var key = 'logCollapsed';
    function apply() { $('#log-content').toggle(localStorage.getItem(key) !== '1'); }
    $(document).on('click', '#log-collapse', function () {
        localStorage.setItem(key, localStorage.getItem(key) === '1' ? '0' : '1');
        apply();
    });
    $(function () { apply(); });
})();

$(document).on('click', '#auth-logout', function () {
    $.post('/logout').always(function () { location.reload(); });
});
