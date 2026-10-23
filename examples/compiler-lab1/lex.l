%option noyywrap
%{
#include <stdio.h>
%}
%%
"if"|"else"|"while"|"for"|"int"|"float"|"char"|"return" { printf("(KW,%s)\n", yytext); }
[a-zA-Z_][a-zA-Z0-9_]* { printf("(ID,%s)\n", yytext); }
[0-9]+ { printf("(INT,%s)\n", yytext); }
"<="|">="|"=="|"!="|"++"|"--"|"+="|"-=" { printf("(OP,%s)\n", yytext); }
[+*/=<>!-] { printf("(OP,%s)\n", yytext); }
[(){};,\[\]] { printf("(SEP,%s)\n", yytext); }
[ \t\r\n]+ ;
. { printf("(ERROR,%s)\n", yytext); }
%%
int main(void) { return yylex(); }
