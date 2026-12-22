import "@typespec/http";
import "@typespec/openapi";
import "@typespec/json-schema";

using Http;
using OpenAPI;
using TypeSpec.JsonSchema;

/** A fixture API for the ciwf contracts check */
@service(#{ title: "Runs" })
@info(#{
  contact: #{
    name: "ciwf",
    url: "https://github.com/sjors-agentic/ci-workflows",
  },
  license: #{ name: "Apache-2.0", identifier: "Apache-2.0" },
})
@server("https://runs.example.invalid", "The fixture server")
@useAuth(BearerAuth)
@tagMetadata("runs", #{ description: "Runs and their state" })
@jsonSchema
namespace Runs;

/** The state of a run */
enum State {
  queued,
  running,
  done,
}

/** A request to start a run */
model RunRequest {
  /** The repository, as owner/name */
  @pattern("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
  repo: string;

  /** How many shards to run */
  @minValue(1)
  @maxValue(16)
  shards?: int32;

  /** Free-form labels */
  @maxItems(8)
  labels?: string[];
}

/** A run */
model Run {
  /** The run id */
  id: string;

  /** The current state */
  state: State;
}

/** A problem report */
@error
model Problem {
  @statusCode _: 400;

  /** What went wrong */
  title: string;
}

/** Start a run */
@summary("Start a run")
@tag("runs")
@route("/runs")
@post
op start(@body body: RunRequest): Run | Problem;
