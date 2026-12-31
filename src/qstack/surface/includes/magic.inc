// qstack magic ISA declarations for the Syrup surface parser.
// Programs use the T and Toffoli gates; only compiler passes create magic states.
#pragma qstack.isa magic;
gate t q;
gate ccx c0, c1, t;
