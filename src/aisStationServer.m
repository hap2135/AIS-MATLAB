classdef aisStationServer < handle
    %aisStationServer Receive AIS from the Pi station (ais-uplink) and log it like aisReceive.
    %   SRV = aisStationServer starts, in the background:
    %     - an SSH reverse tunnel to the Pi (ssh -R 5000:127.0.0.1:5000), so the Pi's ais-uplink
    %       can reach this PC with Tailscale Shields Up still on and no firewall rule;
    %     - a TCP server on 127.0.0.1:5000 that checks the shared token, de-duplicates on seq,
    %       flags gaps in seq, writes each batch to disk and only then acknowledges it;
    %     - a window with the link status, a map of the stations and the latest messages.
    %   The command prompt stays free. Close the window or call delete(SRV) to stop.
    %
    %   Writes to logs\ (the same files as aisReceive, so plotAisMap, plotVesselTrack and
    %   aisWatchReport work on them):
    %     ais_<stamp>.nmea, ais_<stamp>.jsonl (plus seq, stationId, clockSynced, ppm; snrDb is
    %     null because AIS-catcher reports signal level, not noise), vessels_<stamp>.csv,
    %     station_health_<stamp>.jsonl (the Pi's health record every minute), and
    %     station_state.mat (last seq per kind and the gaps, so a restart does not duplicate).
    %
    %   Options: Port (5000), Tunnel (true), PiHost ("ferrydot@100.78.122.20"), RemotePort (5000),
    %   TokenFile (%USERPROFILE%\.ais-station\token), OutputFolder (logs\), ShowUI (true),
    %   Listen (true), Verbose (true: one status line a minute).
    %
    %   Example:
    %     srv = aisStationServer;     % ... later:  srv.Gaps, srv.LatestHealth, delete(srv)

    properties (SetAccess = private)
        Options
        Files                   % struct: nmea, jsonl, csv, health, state
        Received = 0            % AIS messages written in this session
        Duplicates = 0          % records skipped because their seq was already logged
        Rejected = 0            % batches refused (bad token)
        DecodeErrors = 0        % AIS records whose NMEA could not be decoded
        Gaps                    % table: stationId, kind, from, to, detected (cumulative)
        LatestHealth = struct() % last health record from the Pi
        LastBatchTime = NaT('TimeZone', 'UTC')
        Connected = false
        TunnelState = "off"
    end
    properties (Dependent)
        Vessels                 % latest state of each station, as aisReceive returns it
        LastSeq                 % struct: last seq logged per kind (most recent station)
    end
    properties (Access = private)
        token
        seqMap
        lastStation = ""
        db
        server = []             % java.net.ServerSocket on 127.0.0.1
        client = []             % the Pi's current connection (java.net.Socket)
        rxBuf = ''
        lastSlow
        tunnel = []
        tunnelStarted = 0
        timerObj = []
        ui = []
        recent
        rxTimes = zeros(0, 2)   % [posix time, channel B?] of recent messages, for the per-minute rate
        nextStatus = 0
        nextCsv = 0
    end

    methods
        function obj = aisStationServer(options)
            arguments
                options.Port (1,1) double = 5000
                options.Tunnel (1,1) logical = true
                options.PiHost (1,1) string = "ferrydot@100.78.122.20"
                options.RemotePort (1,1) double = 5000
                options.TokenFile (1,1) string = fullfile(getenv('USERPROFILE'), '.ais-station', 'token')
                options.OutputFolder (1,1) string = fullfile(fileparts(fileparts(mfilename('fullpath'))), 'logs')
                options.ShowUI (1,1) logical = true
                options.Listen (1,1) logical = true
                options.Verbose (1,1) logical = true
            end
            obj.Options = options;
            if ~isfile(options.TokenFile)
                error('aisStationServer:noToken', ['No token file %s. Copy it from the Pi: ' ...
                    'ssh ferrydot@100.78.122.20 sudo cat /etc/ais-uplink/token'], options.TokenFile);
            end
            obj.token = strtrim(fileread(options.TokenFile));
            if ~isfolder(options.OutputFolder), mkdir(options.OutputFolder); end
            stamp = char(datetime('now', 'Format', 'yyyyMMdd_HHmmss'));
            f = @(name) char(fullfile(options.OutputFolder, name));
            obj.Files = struct('nmea', f(['ais_' stamp '.nmea']), 'jsonl', f(['ais_' stamp '.jsonl']), ...
                'csv', f(['vessels_' stamp '.csv']), 'health', f(['station_health_' stamp '.jsonl']), ...
                'state', f('station_state.mat'));
            obj.db = containers.Map('KeyType', 'double', 'ValueType', 'any');
            obj.recent = cell(0, 6);
            obj.loadState();

            if options.Listen
                try
                    obj.server = java.nio.channels.ServerSocketChannel.open();
                    obj.server.socket().bind(java.net.InetSocketAddress('127.0.0.1', options.Port), 5);
                    obj.server.configureBlocking(false);
                catch e
                    error('aisStationServer:port', 'Cannot listen on 127.0.0.1:%d (%s). Is another server running?', ...
                        options.Port, e.message);
                end
            end
            obj.lastSlow = tic;
            if options.Tunnel
                obj.startTunnel();
            end
            if options.ShowUI
                obj.createUI();
            end
            if options.Listen || options.Tunnel || options.ShowUI
                obj.timerObj = timer('Period', 0.25,'ExecutionMode', 'fixedSpacing', 'BusyMode', 'drop', ...
                    'TimerFcn', @(~, ~) obj.tick(), 'Name', 'aisStationServer');
                start(obj.timerObj);
            end
            if options.Verbose
                fprintf('AIS station server: 127.0.0.1:%d, tunnel %s, logging to %s\n', options.Port, ...
                    obj.TunnelState, obj.Files.jsonl);
            end
        end

        function delete(obj)
            if ~isempty(obj.timerObj) && isvalid(obj.timerObj)
                stop(obj.timerObj); delete(obj.timerObj);
            end
            obj.closeClient();
            if ~isempty(obj.server)
                try, obj.server.close(); catch, end %#ok<NOCOM>
                obj.server = [];
            end
            obj.stopTunnel();
            if ~isempty(obj.db) && obj.db.Count > 0
                obj.writeVessels();
            end
            if ~isempty(obj.ui) && isvalid(obj.ui.figure)
                delete(obj.ui.figure);
            end
        end

        function reply = processLine(obj, line)
            %processLine Handle one batch line from ais-uplink; returns the reply line.
            try
                b = jsondecode(char(line));
            catch
                reply = '{"error":"bad json"}';
                return
            end
            if ~isstruct(b) || ~all(isfield(b, {'kind', 'token', 'stationId', 'records', 'lastSeq'}))
                reply = '{"error":"missing fields"}';
                return
            end
            if ~strcmp(b.token, obj.token)
                obj.Rejected = obj.Rejected + 1;
                reply = '{"error":"bad token"}';
                return
            end
            kind = char(b.kind);
            if ~ismember(kind, {'ais', 'health'})
                reply = '{"error":"unknown kind"}';
                return
            end
            recs = b.records;
            if isstruct(recs), recs = num2cell(recs); end
            station = char(b.stationId);
            key = [station '|' kind];
            last = NaN;
            if isKey(obj.seqMap, key), last = obj.seqMap(key); end
            fresh = {};
            gaps = obj.Gaps([], :);
            for k = 1:numel(recs)
                seq = recs{k}.seq;
                if ~isnan(last) && seq <= last
                    obj.Duplicates = obj.Duplicates + 1;
                    continue
                end
                if ~isnan(last) && seq > last + 1
                    gaps(end+1, :) = {string(station), string(kind), last + 1, seq - 1, ...
                        datetime('now', 'TimeZone', 'UTC')}; %#ok<AGROW>
                    warning('aisStationServer:gap', '%s %s: seq %d-%d missing', station, kind, last + 1, seq - 1);
                end
                last = seq;
                fresh{end+1} = recs{k}; %#ok<AGROW>
            end
            try
                if strcmp(kind, 'ais')
                    obj.writeAis(fresh, station);
                else
                    obj.writeHealth(fresh, station);
                end
                if ~isnan(last), obj.seqMap(key) = last; end
                obj.Gaps = [obj.Gaps; gaps];
                obj.lastStation = string(station);
                obj.saveState();
            catch e
                reply = jsonencode(struct('error', ['server could not store batch: ' e.message]));
                return
            end
            obj.LastBatchTime = datetime('now', 'TimeZone', 'UTC');
            reply = jsonencode(struct('ack', b.lastSeq));
        end

        function writeVessels(obj)
            t = obj.Vessels;
            if ~isempty(t), writetable(t, obj.Files.csv); end
        end

        function t = get.Vessels(obj)
            t = table();
            if obj.db.Count == 0, return; end
            t = struct2table(cell2mat(obj.db.values'));
            t = sortrows(t, 'lastSeen', 'descend');
        end

        function s = get.LastSeq(obj)
            s = struct();
            for k = obj.seqMap.keys
                parts = split(string(k{1}), '|');
                if parts(1) == obj.lastStation
                    s.(parts(2)) = obj.seqMap(k{1});
                end
            end
        end

        function str = statusText(obj)
            now_ = posixtime(datetime('now', 'TimeZone', 'UTC'));
            obj.rxTimes(obj.rxTimes(:, 1) < now_ - 60, :) = [];
            link = "waiting for the Pi";
            if obj.Connected, link = "Pi connected"; end
            age = "never";
            if ~isnat(obj.LastBatchTime)
                age = sprintf('%.0f s ago', seconds(datetime('now', 'TimeZone', 'UTC') - obj.LastBatchTime));
            end
            seqs = obj.LastSeq;
            lastAis = NaN;
            if isfield(seqs, 'ais'), lastAis = seqs.ais; end
            str = sprintf('%s (tunnel %s) | last batch %s | last min: A %d, B %d | seq %d | gaps %d | dup %d | stations %d', ...
                link, obj.TunnelState, age, nnz(~obj.rxTimes(:, 2)), nnz(obj.rxTimes(:, 2)), lastAis, ...
                height(obj.Gaps), obj.Duplicates, obj.db.Count);
            h = obj.LatestHealth;
            if isfield(h, 'backlog')
                str = sprintf('%s\nPi: backlog %d, dropped %d, ref station %s s ago, clock synced %d, CPU %s C, boot #%s, %s', ...
                    str, h.backlog, val(h, 'dropped'), num2str(val(h, 'referenceAgeS')), val(h, 'clockSynced'), ...
                    num2str(val(h, 'cpuTempC')), num2str(val(h, 'bootCount')), char(val(h, 'time')));
            end
        end
    end

    methods (Access = private)
        function writeAis(obj, recs, station)
            if isempty(recs), return; end
            nmeaLines = strings(0, 1);
            jsonLines = strings(0, 1);
            for k = 1:numel(recs)
                r = recs{k};
                nmea = cellstr(r.nmea);
                nmeaLines = [nmeaLines; string(nmea(:))]; %#ok<AGROW>
                try
                    msg = aisDecodeMessage(aisNmeaToBits(nmea));
                catch
                    obj.DecodeErrors = obj.DecodeErrors + 1;
                    continue
                end
                level = val(r, 'signalLevelDb');
                record = struct('time', r.time, 'channel', r.channel, 'signalLevelDb', level, ...
                    'snrDb', NaN, 'nmea', {nmea(:)'}, 'message', msg, 'seq', r.seq, ...
                    'stationId', station, 'clockSynced', logical(val(r, 'clockSynced')), 'ppm', val(r, 'ppm'));
                jsonLines(end+1, 1) = string(jsonencode(record)); %#ok<AGROW>
                when = datetime(r.time, 'InputFormat', 'yyyy-MM-dd''T''HH:mm:ss.SSS''Z''', 'TimeZone', 'UTC');
                updateVessel(obj.db, msg, when, level);
                obj.recent(end+1, :) = {string(char(when, 'HH:mm:ss')), string(r.channel), msg.mmsi, msg.type, ...
                    level, summarize(msg, obj.db)};
                obj.rxTimes(end+1, :) = [posixtime(datetime('now', 'TimeZone', 'UTC')), strcmp(r.channel, 'B')];
            end
            appendLines(obj.Files.nmea, nmeaLines);
            appendLines(obj.Files.jsonl, jsonLines);
            obj.Received = obj.Received + numel(jsonLines);
            if size(obj.recent, 1) > 200
                obj.recent = obj.recent(end-199:end, :);
            end
        end

        function writeHealth(obj, recs, station)
            if isempty(recs), return; end
            lines = strings(numel(recs), 1);
            for k = 1:numel(recs)
                r = recs{k};
                r.stationId = station;
                lines(k) = string(jsonencode(r));
            end
            appendLines(obj.Files.health, lines);
            obj.LatestHealth = recs{end};
        end

        function loadState(obj)
            obj.seqMap = containers.Map('KeyType', 'char', 'ValueType', 'double');
            obj.Gaps = table('Size', [0 5], 'VariableTypes', {'string', 'string', 'double', 'double', 'datetime'}, ...
                'VariableNames', {'stationId', 'kind', 'from', 'to', 'detected'});
            obj.Gaps.detected.TimeZone = 'UTC';
            if isfile(obj.Files.state)
                s = load(obj.Files.state);
                if ~isempty(s.keys)
                    obj.seqMap = containers.Map(s.keys, s.values);
                end
                obj.Gaps = s.gaps;
                obj.lastStation = s.lastStation;
            end
        end

        function saveState(obj)
            keys = obj.seqMap.keys; values = obj.seqMap.values; %#ok<NASGU>
            gaps = obj.Gaps; lastStation = obj.lastStation; %#ok<NASGU>
            tmp = [obj.Files.state '.tmp.mat'];
            save(tmp, 'keys', 'values', 'gaps', 'lastStation');
            movefile(tmp, obj.Files.state, 'f');    % never leave a half-written state file
        end

        function pollSocket(obj)
            % Non-blocking Java NIO socket polled from the timer (base MATLAB has no tcpserver).
            if isempty(obj.server), return; end
            c = obj.server.accept();                % empty when nobody is waiting
            if ~isempty(c)                          % a new connection replaces the old one: the
                obj.closeClient();                  % Pi reconnects after any error on its side
                c.configureBlocking(false);
                obj.client = c;
                obj.Connected = true;
            end
            if isempty(obj.client), return; end
            try
                buf = java.nio.ByteBuffer.allocate(65536);
                while true
                    buf.clear();
                    n = obj.client.read(buf);
                    if n < 0, obj.closeClient(); return; end   % the Pi hung up
                    if n == 0, break; end
                    bytes = typecast(int8(buf.array()), 'uint8');
                    obj.rxBuf = [obj.rxBuf char(reshape(bytes(1:n), 1, []))];
                end
                while true
                    nl = find(obj.rxBuf == newline, 1);
                    if isempty(nl), break; end
                    line = native2unicode(uint8(obj.rxBuf(1:nl-1)), 'UTF-8');
                    obj.rxBuf(1:nl) = [];
                    if isempty(strtrim(line)), continue; end
                    reply = unicode2native([obj.processLine(line) newline], 'UTF-8');
                    out = java.nio.ByteBuffer.wrap(typecast(reply, 'int8'));
                    t0 = tic;
                    while out.hasRemaining() && toc(t0) < 5
                        obj.client.write(out);
                    end
                end
            catch e
                warning('aisStationServer:socket', 'connection dropped: %s', e.message);
                obj.closeClient();
            end
        end

        function closeClient(obj)
            if ~isempty(obj.client)
                try, obj.client.close(); catch, end %#ok<NOCOM>
            end
            obj.client = [];
            obj.rxBuf = '';
            obj.Connected = false;
        end

        function startTunnel(obj)
            obj.stopTunnel();
            ssh = 'C:\Windows\System32\OpenSSH\ssh.exe';
            if ~isfile(ssh), ssh = 'ssh'; end
            psi = System.Diagnostics.ProcessStartInfo(ssh, sprintf([ ...
                '-N -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 ' ...
                '-o ServerAliveCountMax=3 -o ConnectTimeout=15 -R %d:127.0.0.1:%d %s'], ...
                obj.Options.RemotePort, obj.Options.Port, obj.Options.PiHost));
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            obj.tunnel = System.Diagnostics.Process.Start(psi);
            obj.tunnelStarted = tic;
            obj.TunnelState = "starting";
        end

        function stopTunnel(obj)
            if ~isempty(obj.tunnel)
                try
                    if ~obj.tunnel.HasExited, obj.tunnel.Kill(); end
                catch
                end
                obj.tunnel = [];
            end
        end

        function checkTunnel(obj)
            if isempty(obj.tunnel), return; end
            if obj.tunnel.HasExited
                obj.TunnelState = sprintf("down (ssh exit %d), retrying", obj.tunnel.ExitCode);
                if toc(obj.tunnelStarted) > 10      % don't hammer the Pi
                    obj.startTunnel();
                end
            elseif toc(obj.tunnelStarted) > 5
                obj.TunnelState = "up";
            end
        end

        function tick(obj)
            try
                obj.pollSocket();
                if toc(obj.lastSlow) < 2, return; end
                obj.lastSlow = tic;
                obj.checkTunnel();
                now_ = posixtime(datetime('now'));
                if obj.Options.Verbose && now_ >= obj.nextStatus
                    if obj.nextStatus > 0
                        fprintf('-- %s  %s\n', char(datetime('now', 'Format', 'HH:mm:ss')), ...
                            strrep(obj.statusText(), newline, ' | '));
                    end
                    obj.nextStatus = now_ + 60;
                end
                if now_ >= obj.nextCsv
                    obj.nextCsv = now_ + 60;
                    obj.writeVessels();
                end
                if ~isempty(obj.ui)
                    if ~isvalid(obj.ui.figure), return; end
                    obj.refreshUI();
                end
            catch e
                warning('aisStationServer:tick', '%s', e.message);
            end
        end

        function createUI(obj)
            fig = uifigure('Name', 'AIS station (Pi ferrydot)', 'Position', [80 80 1300 720]);
            theme(fig, 'light');
            fig.CloseRequestFcn = @(~, ~) delete(obj);
            g = uigridlayout(fig, [2 2], 'RowHeight', {'fit', '1x'}, 'ColumnWidth', {'1x', '1.3x'});
            status = uilabel(g, 'Text', 'Starting...', 'FontName', 'Consolas', 'FontSize', 13, 'WordWrap', 'on');
            status.Layout.Column = [1 2];
            map = geoaxes(g);
            try
                geobasemap(map, 'streets-light');
            catch
                geobasemap(map, 'darkwater');
            end
            geolimits(map, [40.62 40.84], [-74.10 -73.90]);
            hold(map, 'on');
            tbl = uitable(g, 'ColumnSortable', true, 'ColumnWidth', {75, 35, 95, 45, 70, 'auto'});
            obj.ui = struct('figure', fig, 'status', status, 'map', map, 'table', tbl, 'shown', -1);
            obj.refreshUI();
        end

        function refreshUI(obj)
            obj.ui.status.Text = obj.statusText();
            if obj.Received == obj.ui.shown, drawnow limitrate; return; end
            obj.ui.shown = obj.Received;
            t = obj.Vessels;
            cla(obj.ui.map);
            if ~isempty(t)
                hasPos = ~isnan(t.latitude);
                if any(hasPos)
                    tp = t(hasPos, :);
                    geoscatter(obj.ui.map, tp.latitude, tp.longitude, 40, categorical(tp.category), 'filled');
                    labels = tp.name;
                    labels(labels == "") = string(tp.mmsi(labels == ""));
                    text(obj.ui.map, tp.latitude, tp.longitude, "  " + labels, 'FontSize', 8);
                end
                title(obj.ui.map, sprintf('%d stations, %d with position', height(t), nnz(hasPos)));
            end
            if ~isempty(obj.recent)
                r = cell2table(flipud(obj.recent), 'VariableNames', {'time UTC', 'ch', 'mmsi', 'type', 'level dB', 'message'});
                r.mmsi = uint32(r.mmsi);
                r.("level dB") = compose("%.1f", r.("level dB"));
                obj.ui.table.Data = r;
                scroll(obj.ui.table, 'top');        % newest first, keep it in view
            end
            drawnow limitrate
        end
    end
end

%% Helpers (vessel database as in aisReceive)

function appendLines(file, lines)
if isempty(lines), return; end
fid = fopen(file, 'a');
if fid < 0, error('aisStationServer:write', 'Cannot write %s', file); end
closer = onCleanup(@() fclose(fid));
fprintf(fid, '%s\n', lines);
end

function v = val(s, name)
v = NaN;
if isfield(s, name) && ~isempty(s.(name)), v = s.(name); end
end

function v = newVessel(mmsi)
v = struct('mmsi', mmsi, 'name', "", 'callsign', "", 'imo', NaN, ...
    'category', "", 'shipType', "", 'length', NaN, 'beam', NaN, ...
    'draught', NaN, 'destination', "", 'eta', "", 'navStatus', "", ...
    'latitude', NaN, 'longitude', NaN, 'speed', NaN, 'course', NaN, ...
    'heading', NaN, 'lastSeen', NaT('TimeZone', 'UTC'), 'messages', 0, ...
    'signalLevelDb', NaN);
end

function updateVessel(db, msg, when, level)
if isKey(db, msg.mmsi)
    v = db(msg.mmsi);
else
    v = newVessel(msg.mmsi);
end
v.messages = v.messages + 1;
v.lastSeen = when;
v.signalLevelDb = round(level, 1);
switch msg.type
    case {1, 2, 3}, v.category = "Class A";
    case {18, 19}, v.category = "Class B";
    case 4, v.category = "Base station";
    case 9, v.category = "SAR aircraft";
    case 21, v.category = "Aid to navigation";
    case 24, if v.category == "", v.category = "Class B"; end
    case 5, if v.category == "", v.category = "Class A"; end
end
if isfield(msg, 'latitude') && isfield(msg, 'longitude') && ...
        ~isnan(msg.latitude) && ~isnan(msg.longitude) && ~ismember(msg.type, [17 22 23])
    v.latitude = msg.latitude;
    v.longitude = msg.longitude;
end
v = copyIfPresent(v, msg, 'speedOverGround', 'speed');
v = copyIfPresent(v, msg, 'courseOverGround', 'course');
v = copyIfPresent(v, msg, 'trueHeading', 'heading');
v = copyIfPresent(v, msg, 'navStatusText', 'navStatus');
v = copyIfPresent(v, msg, 'shipName', 'name');
v = copyIfPresent(v, msg, 'name', 'name');
v = copyIfPresent(v, msg, 'callsign', 'callsign');
v = copyIfPresent(v, msg, 'shipTypeText', 'shipType');
v = copyIfPresent(v, msg, 'aidTypeText', 'shipType');
v = copyIfPresent(v, msg, 'destination', 'destination');
v = copyIfPresent(v, msg, 'etaText', 'eta');
if isfield(msg, 'imo') && msg.imo > 0, v.imo = msg.imo; end
if isfield(msg, 'length') && msg.length > 0, v.length = msg.length; end
if isfield(msg, 'beam') && msg.beam > 0, v.beam = msg.beam; end
if isfield(msg, 'draught') && msg.draught > 0, v.draught = msg.draught; end
db(msg.mmsi) = v;
end

function v = copyIfPresent(v, msg, from, to)
if ~isfield(msg, from), return; end
value = msg.(from);
if (ischar(value) || isstring(value)) && strlength(value) > 0
    v.(to) = string(value);
elseif isnumeric(value) && ~isnan(value)
    v.(to) = value;
end
end

function str = summarize(msg, db)
v = db(msg.mmsi);
str = sprintf('T%d %s', msg.type, msg.typeName);
if v.name ~= "", str = sprintf('%s  %s', v.name, str); end
if isfield(msg, 'speedOverGround') && ~isnan(msg.speedOverGround)
    str = sprintf('%s  %.1f kn', str, msg.speedOverGround);
end
if isfield(msg, 'destination') && ~isempty(msg.destination)
    str = sprintf('%s  -> %s', str, msg.destination);
end
end
