import test from "node:test";
import assert from "node:assert/strict";

import { normalizeEvent } from "../src/platform.js";
import { generateReply } from "../src/ai.js";

test("worker treats !, - and / as explicit command prefixes", () => {
  for (const command of ["!menu", "-menu", "/menu"]) {
    const normalized = normalizeEvent({
      type: "message",
      data: {
        content: command,
        thread_id: "room-1",
        author: { id: "member-1" },
      },
    }, { ANARCHY_COMMAND_PREFIX: "!" });

    assert.equal(normalized.shouldRespond, true, command);
  }
});

test("worker removes slash prefix before building AI prompt", async () => {
  let captured;
  const reply = await generateReply({
    data: {
      content: "/consulta de prueba",
      author: { nickname: "Persona" },
    },
  }, {
    AI_MODEL: "test-model",
    AI: {
      run: async (_model, input) => {
        captured = input;
        return { response: "Respuesta de prueba" };
      },
    },
  });

  assert.equal(reply, "Respuesta de prueba");
  assert.match(captured.messages[1].content, /consulta de prueba/);
  assert.doesNotMatch(captured.messages[1].content, /Mensaje actual:\n\/consulta/);
});
