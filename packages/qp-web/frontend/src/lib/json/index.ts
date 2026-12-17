export {
  DEFAULT_MAX_DEPTH,
  DEFAULT_MAX_LENGTH,
  escapeJsonString,
  JsonError,
  JsonNum,
  parseJson,
  stringifyJson,
  type JsonValue,
  type ParseJsonOptions,
} from './lossless';
export {
  parseStoredJson,
  stringifyStoredJson,
  wireJson,
  type WirePrimitive,
  type WireValue,
} from './wire';
