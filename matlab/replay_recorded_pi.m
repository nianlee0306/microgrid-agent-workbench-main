function trace = replay_recorded_pi(errorLog, controlDt, enabled, params)
% Pure replay of the ordinary PI update in the supplied PI9063 PWM frequency
% and stator voltage controllers. controlDt is zero on logged hold samples.
% params = [bias, Kp, Ki, Kaw, commandMin, commandMax, slewRate].
bias = params(1);
kp = params(2);
ki = params(3);
kaw = params(4);
command = bias;
integral = 0;
wasEnabled = false;
trace = zeros(2, numel(errorLog));
for k = 1:numel(errorLog)
    err = errorLog(k);
    dt = controlDt(k);
    if enabled(k) && ~wasEnabled
        integral = command - bias - kp * err;
    end
    wasEnabled = logical(enabled(k));
    if enabled(k) && dt > 0
        raw = bias + kp * err + integral;
        bounded = min(max(raw, params(5)), params(6));
        delta = params(7) * dt;
        command = min(max(bounded, command - delta), command + delta);
        integral = integral + dt * (ki * err + kaw * (command - raw));
        trace(2,k) = raw ~= bounded;
    end
    trace(1,k) = command;
end
end
