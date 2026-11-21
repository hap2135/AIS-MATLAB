function tests = testAisStationServer
%testAisStationServer Tests for the PC end of the Pi station (phase 1). runtests('testAisStationServer')
tests = functiontests(localfunctions);
end

function setup(testCase)
testCase.TestData.out = tempname;
mkdir(testCase.TestData.out);
testCase.TestData.token = fullfile(testCase.TestData.out, 'token');
writelines("secret-token", testCase.TestData.token);
end

function teardown(testCase)
close(findall(groot, 'Type', 'figure'));
fclose('all');
rmdir(testCase.TestData.out, 's');
end

function srv = newServer(testCase, varargin)
srv = aisStationServer('OutputFolder', testCase.TestData.out, 'TokenFile', testCase.TestData.token, ...
    'Listen', false, 'Tunnel', false, 'ShowUI', false, varargin{:});
testCase.addTeardown(@delete, srv);
end

function line = batch(kind, seqs, varargin)
% A batch line as ais-uplink sends it. varargin: name/value overrides of the batch fields.
pos = {'!AIVDM,1,1,,B,177KQJ5000G?tO`K>RA1wUbN0TKH,0*5C'};
recs = cell(1, numel(seqs));
for k = 1:numel(seqs)
    t = datetime(2026, 11, 21, 19, 59, 16.828, 'TimeZone', 'UTC') + seconds(10*(seqs(k) - 1));
    recs{k} = struct('seq', seqs(k), 'time', char(t, 'yyyy-MM-dd''T''HH:mm:ss.SSS''Z'''), 'clockSynced', true, ...
        'channel', 'B', 'signalLevelDb', -35.7, 'ppm', 2.05, 'nmea', {pos});
end
b = struct('kind', kind, 'stationId', 'ferrydot-01', 'token', 'secret-token', ...
    'firstSeq', seqs(1), 'lastSeq', seqs(end), 'records', {recs});
for k = 1:2:numel(varargin)
    b.(varargin{k}) = varargin{k+1};
end
line = jsonencode(b);
end

function recs = readJsonl(file)
lines = readlines(file, 'EmptyLineRule', 'skip');
recs = cellfun(@jsondecode, cellstr(lines), 'UniformOutput', false);
end

function testAisBatchIsDecodedLoggedAndAcknowledged(testCase)
srv = newServer(testCase);
reply = jsondecode(srv.processLine(batch('ais', [1 2])));
verifyEqual(testCase, reply.ack, 2);
recs = readJsonl(srv.Files.jsonl);
verifyNumElements(testCase, recs, 2);
r = recs{1};
verifyEqual(testCase, [r.seq r.message.mmsi], [1 477553000]);
verifyEqual(testCase, r.stationId, 'ferrydot-01');
verifyEqual(testCase, r.signalLevelDb, -35.7);
verifyEqual(testCase, r.time, '2026-11-21T19:59:16.828Z');
verifyTrue(testCase, isempty(r.snrDb));             % AIS-catcher gives no noise floor: null
verifyEqual(testCase, readlines(srv.Files.nmea, 'EmptyLineRule', 'skip'), ...
    ["!AIVDM,1,1,,B,177KQJ5000G?tO`K>RA1wUbN0TKH,0*5C"; "!AIVDM,1,1,,B,177KQJ5000G?tO`K>RA1wUbN0TKH,0*5C"]);
verifyEqual(testCase, srv.Received, 2);
end

function testMultiSentenceRecordDecodesAsOneMessage(testCase)
srv = newServer(testCase);
b = jsondecode(batch('ais', 1));
b.records.nmea = {'!AIVDM,2,1,1,A,55?MbV02;H;s<HtKR20EHE:0@T4@Dn2222222216L961O5Gf0NSQEp6ClRp8,0*1C'; ...
    '!AIVDM,2,2,1,A,88888888880,2*25'};
srv.processLine(jsonencode(b));
recs = readJsonl(srv.Files.jsonl);
verifyEqual(testCase, recs{1}.message.shipName, 'EVER DIADEM');
verifyEqual(testCase, srv.Vessels.name(srv.Vessels.mmsi == 351759000), "EVER DIADEM");
end

function testBadTokenIsRejectedAndNothingWritten(testCase)
srv = newServer(testCase);
reply = jsondecode(srv.processLine(batch('ais', 1, 'token', 'wrong')));
verifyTrue(testCase, isfield(reply, 'error') && ~isfield(reply, 'ack'));
verifyEqual(testCase, srv.Received, 0);
verifyEqual(testCase, srv.Rejected, 1);
verifyFalse(testCase, isfile(srv.Files.jsonl) && strlength(fileread(srv.Files.jsonl)) > 0);
end

function testGarbageLineGetsErrorReply(testCase)
srv = newServer(testCase);
reply = jsondecode(srv.processLine('this is not json'));
verifyTrue(testCase, isfield(reply, 'error'));
end

function testResentBatchIsAcknowledgedButNotDuplicated(testCase)
srv = newServer(testCase);
srv.processLine(batch('ais', [1 2 3]));
reply = jsondecode(srv.processLine(batch('ais', [2 3 4])));   % ack was lost, Pi resends
verifyEqual(testCase, reply.ack, 4);
recs = readJsonl(srv.Files.jsonl);
verifyEqual(testCase, cellfun(@(r) r.seq, recs)', [1 2 3 4]);
verifyEqual(testCase, srv.Duplicates, 2);
end

function testSeqGapIsReported(testCase)
srv = newServer(testCase);
srv.processLine(batch('ais', [1 2]));
srv.processLine(batch('ais', [6 7]));
verifyEqual(testCase, height(srv.Gaps), 1);
verifyEqual(testCase, [srv.Gaps.from srv.Gaps.to], [3 5]);
verifyEqual(testCase, string(srv.Gaps.kind), "ais");
end

function testSeqStateSurvivesRestart(testCase)
srv = newServer(testCase);
srv.processLine(batch('ais', [1 2 3]));
delete(srv);
srv2 = newServer(testCase);
reply = jsondecode(srv2.processLine(batch('ais', [3 4])));
verifyEqual(testCase, reply.ack, 4);
verifyEqual(testCase, srv2.Duplicates, 1);
verifyEqual(testCase, height(srv2.Gaps), 0);
verifyEqual(testCase, srv2.LastSeq.ais, 4);
end

function testHealthBatchIsStoredSeparately(testCase)
srv = newServer(testCase);
h = struct('seq', 1, 'time', '2026-11-21T20:00:00.000Z', 'msgsA', 10, 'msgsB', 12, 'backlog', 0, ...
    'dropped', 0, 'referenceAgeS', 4.2);
line = jsonencode(struct('kind', 'health', 'stationId', 'ferrydot-01', 'token', 'secret-token', ...
    'firstSeq', 1, 'lastSeq', 1, 'records', {{h}}));
reply = jsondecode(srv.processLine(line));
verifyEqual(testCase, reply.ack, 1);
verifyEqual(testCase, srv.LatestHealth.msgsB, 12);
health = readJsonl(srv.Files.health);
verifyEqual(testCase, health{1}.referenceAgeS, 4.2);
verifyEqual(testCase, srv.Received, 0);             % health is not AIS traffic
verifyEqual(testCase, srv.LastSeq.health, 1);
end

function testUndecodableRecordIsCountedNotFatal(testCase)
srv = newServer(testCase);
b = jsondecode(batch('ais', [1 2]));
b.records(1).nmea = {'!AIVDM,1,1,,B,177KQJ5000G?tO`K>RA1wUbN0TKH,0*00'};   % bad checksum
reply = jsondecode(srv.processLine(jsonencode(b)));
verifyEqual(testCase, reply.ack, 2);
verifyEqual(testCase, srv.DecodeErrors, 1);
verifyNumElements(testCase, readJsonl(srv.Files.jsonl), 1);
end

function testOverTcpWithAck(testCase)
port = 5099;
srv = newServer(testCase, Listen=true, Port=port);
c = tcpclient('127.0.0.1', port, 'Timeout', 5);
configureTerminator(c, 'LF');
writeline(c, batch('ais', [1 2 3]));
deadline = tic;
while c.NumBytesAvailable == 0 && toc(deadline) < 5
    pause(0.05);                                    % lets the server callback run
end
reply = jsondecode(readline(c));
verifyEqual(testCase, reply.ack, 3);
verifyEqual(testCase, srv.Received, 3);
clear c
end

function testOutputWorksWithAnalysisTools(testCase)
srv = newServer(testCase);
srv.processLine(batch('ais', 1:5));
srv.writeVessels();
verifyTrue(testCase, isfile(srv.Files.csv));
plotAisMap(srv.Files.jsonl);
track = plotVesselTrack(srv.Files.jsonl, 477553000);
verifyEqual(testCase, height(track), 5);
report = aisWatchReport(srv.Files.jsonl, table("Op", "SHIP", 477553000, "seen", ...
    'VariableNames', {'Operator', 'Name', 'MMSI', 'Status'}));
verifyEqual(testCase, report.Messages(1), 5);
end
