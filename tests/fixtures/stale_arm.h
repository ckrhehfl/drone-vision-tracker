#pragma once
#include <cassert>
#include <string>

// Each native harness includes its actual sketch before this fixture.
inline void queueBytes(const std::string &bytes) {
  for (char c : bytes) Serial.input.push_back(c);
}
inline void processInput() {
  while (Serial.available()) loop();
}
inline void checkExpiredArm(const std::string &scenario, const std::string &armFields,
                            const char *move, unsigned long &nextReadDelay) {
  assert(armed);
  const std::string arm = "ARM,ABCDEF12,14" + armFields + "\r\n";
  fakeTime += WATCHDOG_MS - 5;
  if (scenario == "expired-split") {
    queueBytes(arm.substr(0, 1));
    processInput();
    fakeTime += 10;
    queueBytes(arm.substr(1));
  } else if (scenario == "expired-at-loop-entry") {
    queueBytes(arm);
    fakeTime += 5;
  } else if (scenario == "expired-past-disarm") {
    nextReadDelay = 10;
    queueBytes("HOLD,ABCDEF12,11\r\nDISARM,ABCDEF12,12\r\nA");
    loop();  // The 32-byte parser budget leaves the next ARM prefix unread.
    assert(!armed && Serial.available() > 0);
    queueBytes(arm.substr(1));
  } else {
    assert(scenario == "expired-queued" || scenario == "expired-queued-prefix");
    nextReadDelay = 10;
    const std::string prefix = "HOLD,ABCDEF12,13\r\n";
    assert(prefix.size() + arm.size() <= 63);  // Fits the Uno serial receive buffer.
    if (scenario == "expired-queued-prefix") {
      queueBytes(prefix + arm.substr(0, 1));
      processInput();
      queueBytes(arm.substr(1));
    } else {
      queueBytes(prefix + arm);
    }
  }
  processInput();
  assert(!armed && Serial.output.find("ERR,ABCDEF12,14,") != std::string::npos);
  assert(Serial.output.find("ACK,ABCDEF12,14,ARMED") == std::string::npos);
  queueBytes(std::string(move) + "\n");
  processInput();
  fakeTime += 100;
  loop();
  assert(!armed && Serial.output.find("ERR,ABCDEF12,15,NOT_ARMED") != std::string::npos);
  queueBytes("ARM,ABCDEF12,16" + armFields + "\n");
  processInput();
  assert(armed && Serial.output.find("ACK,ABCDEF12,16,ARMED") != std::string::npos);
}
